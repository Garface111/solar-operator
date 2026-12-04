"""
Notification helpers — welcome emails to customers + internal alerts to us.

For MVP: uses simple SMTP via Resend.com (free tier 100 emails/day) OR falls back
to logging if no email credentials are configured. Wire up RESEND_API_KEY later.

Resend is chosen because: 1 API call, no OAuth dance, no Gmail rate limits,
free for our volume.
"""
from __future__ import annotations
import os
import threading
from contextvars import ContextVar
import re
import logging
import json
import urllib.request
import urllib.error

from .email_skin import render_email_skin, render_email_skin_text, link_color
from . import branding

logger = logging.getLogger(__name__)

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
FROM_ADDRESS = os.getenv("MAIL_FROM", "Solar Operator <admin@solaroperator.org>")
INTERNAL_ALERT_TO = os.getenv("INTERNAL_ALERT_TO", "ford.genereaux@dysonswarmtechnologies.com")
EXTENSION_INSTALL_URL = os.getenv(
    "EXTENSION_INSTALL_URL",
    "https://chromewebstore.google.com/detail/solar-operator-sync"
)


_send_failure: ContextVar[dict] = ContextVar("send_failure", default={})

_send_outcome: ContextVar[str] = ContextVar("send_outcome", default="not_sent")

_resend_receipt: ContextVar[str | None] = ContextVar("resend_receipt", default=None)


def last_resend_id() -> str | None:
    """Resend email id from the most recent successful `_send_via_resend` call.

    None on failure, dry-run, or when no real send has run yet. Callers that
    need delivery-truth (offtaker invoices) read this immediately after send.
    """
    return _resend_receipt.get()


def _send_via_resend(to: str, subject: str, html: str, text: str | None = None,
                     attachments: list[dict] | None = None,
                     cc: list[str] | str | None = None,
                     bcc: list[str] | str | None = None,
                     from_addr: str | None = None,
                     reply_to: str | None = None,
                     headers: dict | None = None,
                     product: str = "nepool",
                     log_failures: bool = True, idempotency_key: str | None = None,
                     tags: list[dict] | None = None) -> bool:
    """Returns True on success, False otherwise. Uses the official Resend
    SDK so we play nice with their Cloudflare bot rules.

    On success also sets `_send_via_resend._last_id` to the Resend email id
    (or None on fail / dry-run). Keep return type bool for all existing callers;
    use `last_resend_id()` when the id is needed.

    from_addr overrides the platform default From header (V2 "send as me").
    reply_to sets a Reply-To so replies still reach a tenant even when we fell
    back to the platform From for an unverified domain.
    cc / bcc add carbon-copy recipients (e.g. the operator BCC'd on every
    offtaker invoice so they always see what the customer received)."""
    # Reset so a prior success never leaks into a later fail/dry-run caller.
    _send_via_resend._last_id = None
    _resend_receipt.set(None)
    _send_outcome.set("not_sent")
    _send_failure.set({})
    # ── Non-prod safety valve (staging/preview) ───────────────────────────
    # The backend infers "prod" from Railway env vars, which a staging deploy
    # also has — so the code cannot tell staging from prod on its own. These
    # two switches make a staging deploy safe to exercise real email flows
    # WITHOUT ever reaching a customer. Prod sets neither → total no-op there.
    #   EMAIL_DRY_RUN=1     → never send; log the intended email and report ok.
    #   EMAIL_SINK_TO=addr  → send for real but redirect EVERY recipient
    #                         (to/cc/bcc) to `addr`, so the operator sees exactly
    #                         what would have gone out while no customer does.
    if os.getenv("EMAIL_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on"):
        logger.warning("EMAIL_DRY_RUN set — NOT sending. to=%s subject=%s", to, subject)
        logger.info("EMAIL(dry) → to=%s subject=%s\n%s", to, subject, text or (html or "")[:500])
        # Dry-run: report ok to callers but never fake a Resend id.
        return True
    _sink = os.getenv("EMAIL_SINK_TO", "").strip()
    if _sink:
        logger.warning(
            "EMAIL_SINK_TO active — redirecting recipients to %s "
            "(orig to=%s cc=%s bcc=%s) subject=%s", _sink, to, cc, bcc, subject)
        subject = f"[STAGING → {to}] {subject}"
        to = _sink
        cc = None
        bcc = None
    if not RESEND_API_KEY:
        logger.warning("RESEND_API_KEY not set — logging email instead of sending.")
        logger.info("EMAIL → to=%s subject=%s\n%s", to, subject, text or (html or "")[:500])
        return False

    try:
        import resend
        resend.api_key = RESEND_API_KEY
    except ImportError as e:
        logger.error("resend SDK not installed: %s", e)
        _send_via_resend._last_error = f"ImportError: {e}"
        return False

    params: dict = {
        "from": from_addr or branding.from_address(product),
        "to": [to] if isinstance(to, str) else list(to),
        "subject": subject,
    }
    # html is optional: a TEXT-ONLY send (html="" / None) produces a real
    # plain-text email rather than a multipart one. Gmail then renders it in the
    # reader's own font like any person-to-person mail, instead of showing our
    # HTML mirror's serif styling. Sending an empty html part would defeat that,
    # so omit the key entirely rather than passing "".
    if html:
        params["html"] = html
    if text:
        params["text"] = text
    if cc:
        params["cc"] = [cc] if isinstance(cc, str) else list(cc)
    if bcc:
        params["bcc"] = [bcc] if isinstance(bcc, str) else list(bcc)
    # Always set a Reply-To to the monitored support inbox so a brand-domain
    # From (whose mailbox may not receive) never strands a customer reply.
    # An explicit reply_to (e.g. report "send as me") is respected as-is.
    params["reply_to"] = reply_to or branding.reply_to_address(product)
    if headers:
        # Custom email headers — In-Reply-To / References / Message-ID for RFC
        # threading (keeps a reply in the same Gmail conversation).
        params["headers"] = {k: v for k, v in headers.items() if v}
    if attachments:
        params["attachments"] = attachments
    if tags:
        params["tags"] = tags

    try:
        _send_outcome.set("unknown")
        result = (resend.Emails.send(params, {"idempotency_key": idempotency_key})
                  if idempotency_key else resend.Emails.send(params))
        # result is a dict like {"id": "xxx"}
        if result and result.get("id"):
            _send_via_resend._last_error = None
            _send_via_resend._last_id = result.get("id")
            _resend_receipt.set(result.get("id"))
            _send_outcome.set("accepted")
            return True
        (logger.error if log_failures else logger.warning)(
            "Resend returned unexpected response: %s", result)
        _send_via_resend._last_error = f"Unexpected response: {result}"
        return False
    except Exception as e:
        (logger.error if log_failures else logger.warning)(
            "Resend send failed: %s: %s", type(e).__name__, e)
        _send_via_resend._last_error = f"{type(e).__name__}: {e}"
        try:
            status = int(getattr(e, "status_code", None) or getattr(e, "code", 0))
        except (ValueError, TypeError):
            status = 0
        headers = getattr(e, "headers", None) or {}
        try:
            retry_after = max(0, float(headers.get("retry-after") or 0))
        except (ValueError, TypeError):
            retry_after = 0
        _send_failure.set({"error": str(e), "code": status, "retry_after": retry_after})
        if 400 <= status < 500 and status != 409:
            _send_outcome.set("not_sent")
        return False


# Module-level defaults so getattr/last_resend_id work before first send.
_send_via_resend._last_id = None  # type: ignore[attr-defined]
_send_via_resend._last_error = None  # type: ignore[attr-defined]


# ── OUTBOUND ARCHIVE (Ford 2026-07-19) ───────────────────────────────────────
# Every outbound email in this codebase funnels through _send_via_resend (the
# only other Resend calls hit /emails/receiving, which is inbound), so ONE
# wrapper here gives total coverage with no per-caller changes.
#
# Implemented as a wrapper rather than edits to the body because the sender has
# five separate return paths (dry-run, import failure, unexpected response,
# exception, success) and an archive that misses a path is worse than none —
# you would trust a log that silently omits exactly the failures you care about.
#
# The id/error contract is preserved for free: the original body assigns to the
# module global `_send_via_resend._last_id`, which resolves at CALL time to
# whatever that name currently binds — i.e. this wrapper. last_resend_id() keeps
# reading the per-call ContextVar; the legacy attribute remains for compatibility.
_send_via_resend_raw = _send_via_resend


# ── RECIPIENT MUTE (Ford 2026-12-03: "stop me from receiving emails from array
# operator") ──────────────────────────────────────────────────────────────────
# EMAIL_MUTED_RECIPIENTS = comma/semicolon list of addresses this codebase never
# mails: they are dropped from to/cc/bcc on every send, whichever job sends it
# (morning digest, inverter alerts, Energy Agent escalations, verification packs,
# billing summaries, operator copies, and anything added later). Gmail matching
# ignores dots and +tags, so muting ford.genereaux@gmail.com also mutes
# ford.genereaux+norwich@gmail.com, but not a different account such as
# ford.genereaux1@gmail.com.
#
# Sign-in and account mail (magic links, email-change confirmation) and sends a
# person triggers on purpose ("send me a test") still go out: a mute must never
# lock anyone out of their account. A send whose every recipient is muted is
# skipped and reported as delivered, so jobs mark it handled instead of retrying
# it forever or raising a send-failure alert. Undo: clear the variable.
_MUTE_EXEMPT_CALLERS = frozenset({
    "account.py:issue_magic_link",
    "account.py:update_email",
    "account.py:test_send_email_template",
    "app.py:test_email",
    "array_owners.py:test_alert_settings",
})


def _mute_key(addr) -> str:
    """Canonical form for mute matching: bare address, lowercase, no +tag;
    Gmail local parts also lose their dots (Gmail ignores them)."""
    a = str(addr or "").strip().lower()
    m = re.search(r"<([^<>]+)>", a)
    if m:
        a = m.group(1).strip()
    local, sep, domain = a.rpartition("@")
    if not sep:
        return a
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}"


def _muted_keys() -> frozenset:
    raw = os.getenv("EMAIL_MUTED_RECIPIENTS", "") or ""
    return frozenset(_mute_key(x) for x in re.split(r"[,;\s]+", raw) if x.strip())


def _split_muted(field, muted: frozenset) -> tuple[list[str], list[str]]:
    """(kept, dropped) for a to/cc/bcc field given as a str, a list, or None."""
    if not field:
        return [], []
    items = [field] if isinstance(field, str) else [str(x) for x in field if x]
    flat: list[str] = []
    for it in items:
        # A bare "a@x, b@y" string is a list; a display name may hold a comma.
        if "," in it and "<" not in it:
            flat.extend(p.strip() for p in it.split(",") if p.strip())
        else:
            flat.append(it.strip())
    kept = [a for a in flat if _mute_key(a) not in muted]
    dropped = [a for a in flat if _mute_key(a) in muted]
    return kept, dropped


def _send_via_resend(to: str, subject: str, html: str, text: str | None = None,
                     attachments: list[dict] | None = None,
                     cc: list[str] | str | None = None,
                     bcc: list[str] | str | None = None,
                     from_addr: str | None = None,
                     reply_to: str | None = None,
                     headers: dict | None = None,
                     product: str = "nepool",
                     log_failures: bool = True, idempotency_key: str | None = None,
                     tags: list[dict] | None = None) -> bool:
    """Pre-flight, send, then archive + monitor.

    Archiving can never affect the send. The pre-flight CAN stop one — but only
    on a proven-undeliverable domain (NXDOMAIN or RFC 7505 null MX), and it
    fails open on every uncertainty, so a slow resolver never costs a customer
    an email. See email_archive.domain_accepts_mail.
    """
    _resend_receipt.set(None)
    _send_outcome.set("not_sent")
    _send_failure.set({})
    _muted = _muted_keys()
    if _muted:
        import sys as _sysm
        try:
            _fm = _sysm._getframe(1)
            _caller = f"{os.path.basename(_fm.f_code.co_filename)}:{_fm.f_code.co_name}"
        except Exception:  # noqa: BLE001
            _caller = ""
        if _caller not in _MUTE_EXEMPT_CALLERS:
            _to_k, _to_d = _split_muted(to, _muted)
            _cc_k, _cc_d = _split_muted(cc, _muted)
            _bcc_k, _bcc_d = _split_muted(bcc, _muted)
            _dropped = _to_d + _cc_d + _bcc_d
            if _dropped:
                if not _to_k:
                    # The muted address was the main recipient: whoever was
                    # copied becomes the recipient instead.
                    if _cc_k:
                        _to_k, _cc_k = _cc_k, []
                    elif _bcc_k:
                        _to_k, _bcc_k = _bcc_k, []
                if not _to_k:
                    logger.info("email muted (no recipient left): subject=%r caller=%s",
                                subject, _caller)
                    _send_via_resend._last_id = None
                    _send_via_resend._last_error = None
                    _send_outcome.set("muted")
                    return True
                logger.info("email muted for %d recipient(s): subject=%r caller=%s",
                            len(_dropped), subject, _caller)
                to = _to_k[0] if len(_to_k) == 1 else _to_k
                cc = _cc_k or None
                bcc = _bcc_k or None
    try:
        import sys as _sys0
        from . import email_archive as _pf
        # PER-RECIPIENT gate. `to` may be a list (the monthly offtaker summary
        # mails the operator plus whoever they added). Checking only to[0] and
        # aborting the whole send meant one mistyped domain silently cost every
        # correctly-spelled recipient their email, and addresses after the
        # first were never checked at all. Drop the proven-dead ones; fail the
        # send only when nobody is left.
        _tos = [to] if isinstance(to, str) else [str(x) for x in (to or []) if x]
        _kept: list[str] = []
        _blocked: list[tuple[str, str]] = []
        for _addr in _tos:
            # Never gate our own alerting on DNS — if that path broke we would
            # lose the very channel that reports the breakage.
            if _pf.is_internal(_addr, subject):
                _kept.append(_addr)
                continue
            deliverable, why = _pf.preflight(_addr)
            if deliverable:
                _kept.append(_addr)
            else:
                _blocked.append((_addr, why))
        if _blocked:
            try:
                f0 = _sys0._getframe(1)
                src0 = f"{os.path.basename(f0.f_code.co_filename)}:{f0.f_code.co_name}"[:80]
            except Exception:  # noqa: BLE001
                src0 = None
            # One row per blocked address, so the audit trail names everyone
            # actually affected rather than just the first.
            for _addr, why in _blocked:
                _pf.record_blocked(_addr, subject, why, source=src0)
        if _tos and not _kept:
            _send_via_resend._last_id = None
            _send_via_resend._last_error = (
                "preflight: %s" % (_blocked[0][1] if _blocked else "no deliverable recipient"))
            return False
        if _blocked:
            # Deliver to the survivors.
            to = _kept[0] if len(_kept) == 1 else _kept
    except Exception as _pfe:  # noqa: BLE001
        logger.warning("email preflight skipped (sending anyway): %s", _pfe)

    ok = _send_via_resend_raw(
        to=to, subject=subject, html=html, text=text, attachments=attachments,
        cc=cc, bcc=bcc, from_addr=from_addr, reply_to=reply_to, headers=headers,
        product=product, log_failures=log_failures,
        **({"idempotency_key": idempotency_key} if idempotency_key else {}),
        **({"tags": tags} if tags else {}),
    )
    receipt = _resend_receipt.get()
    outcome = _send_outcome.get()
    failure = _send_failure.get()
    try:
        import sys as _sys
        from . import email_archive as _arch
        # Provenance: which job actually sent this. Answers "who emailed the
        # customer at 11:20?" without grepping the whole codebase.
        try:
            f = _sys._getframe(1)
            src = f"{os.path.basename(f.f_code.co_filename)}:{f.f_code.co_name}"[:80]
        except Exception:  # noqa: BLE001
            src = None
        _arch.record(
            to_email=to if isinstance(to, str) else ", ".join(to),
            subject=subject, html=html, text=text, product=product, source=src,
            resend_id=last_resend_id(),
            ok=bool(ok),
            dry_run=os.getenv("EMAIL_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on"),
            cc=cc, bcc=bcc, from_addr=from_addr, attachments=attachments,
        )
    except Exception as _e:  # noqa: BLE001
        logger.warning("email archive skipped (email still sent): %s", _e)
    finally:
        # Archive monitoring may itself send an alert on this same call stack.
        # Restore the original invoice receipt after that nested send.
        _resend_receipt.set(receipt)
        _send_outcome.set(outcome)
        _send_failure.set(failure)
    return ok


_send_via_resend._last_id = None  # type: ignore[attr-defined]
_send_via_resend._last_error = None  # type: ignore[attr-defined]


def send_workbook_email(to: str, subject: str, html: str, text: str,
                        workbook_path: str, filename: str | None = None,
                        from_addr: str | None = None,
                        reply_to: str | None = None) -> bool:
    """Send a workbook as a base64-encoded attachment via Resend.

    When from_addr is given (V2 "send as me") and the send fails — the usual
    cause is Resend refusing an unverified sender domain — we retry ONCE from
    the platform default address, preserving the tenant address as Reply-To so
    the client's reply still reaches them. Delivery beats vanity."""
    import base64, pathlib as _p
    p = _p.Path(workbook_path)
    if not p.exists():
        logger.error("Workbook missing: %s", workbook_path)
        return False
    encoded = base64.b64encode(p.read_bytes()).decode()
    attachments = [{"filename": filename or p.name, "content": encoded}]

    # Wrap the operator's rendered body in the skin. The skin provides the brand
    # header/footer + a visible attachment chip; the operator's template HTML
    # is the entire body content.  Do NOT pass the subject as intro_line — the
    # subject is already visible in the recipient's inbox row and repeating it
    # as a subhead reads as a glitch (Ford Jun 8'26 fix).
    wrapped_html = render_email_skin(
        preheader="Your quarterly solar generation report is attached.",
        headline="NEPOOL Operator",
        intro_line="",  # falls back to brand tagline
        body_html=html,
        attachment_label=filename or p.name,
        attachment_size_bytes=p.stat().st_size,
    )
    wrapped_text = render_email_skin_text(
        headline="NEPOOL Operator",
        intro_line="",
        body_text=text,
        attachment_label=filename or p.name,
    )

    # No "send as me" identity — use the platform brand From directly.
    if not from_addr:
        return _send_via_resend(
            to=to, subject=subject, html=wrapped_html, text=wrapped_text,
            attachments=attachments, from_addr=None, reply_to=reply_to,
        )

    # A real custom domain MIGHT be a verified sender — try it once. Its failure
    # is expected/recoverable (we retry below), so don't log it as an error. A
    # free-mail From (gmail/yahoo/...) can NEVER be verified, so we skip straight
    # to the platform send rather than fail + spam Sentry on every report.
    if not _is_free_mail(from_addr):
        ok = _send_via_resend(
            to=to, subject=subject, html=wrapped_html, text=wrapped_text,
            attachments=attachments, from_addr=from_addr, reply_to=reply_to,
            log_failures=False,
        )
        if ok:
            return True
        logger.warning(
            "Custom From %r failed (unverified domain?) — retrying from platform "
            "default with Reply-To preserved.", from_addr)

    # Platform send: keep the operator's NAME ("Op via NEPOOL Operator") and their
    # address as Reply-To so the client's reply still reaches them. Delivery beats
    # vanity. A failure HERE is a real outage on a verified domain — log it.
    op_name = _name_part(from_addr)
    fallback_from = (
        f'"{op_name} via NEPOOL Operator" <{_addr_only(FROM_ADDRESS)}>'
        if op_name else FROM_ADDRESS
    )
    fallback_reply = reply_to or _addr_only(from_addr)
    return _send_via_resend(
        to=to, subject=subject, html=wrapped_html, text=wrapped_text,
        attachments=attachments, from_addr=fallback_from, reply_to=fallback_reply,
    )


def _addr_only(from_header: str) -> str:
    """Extract the bare address from a 'Name <addr@x>' header."""
    if "<" in from_header and ">" in from_header:
        return from_header.split("<", 1)[1].split(">", 1)[0].strip()
    return from_header.strip()


def _name_part(from_header: str) -> str:
    """Extract the display name from a 'Name <addr@x>' header, or empty string."""
    if "<" in from_header:
        return from_header.split("<", 1)[0].strip().strip('"').strip("'")
    return ""


# Free-mail providers can never be verified as a Resend *sending* domain, so a
# "send as me" From on one of these is a guaranteed rejection. We skip the doomed
# attempt and send from the platform default instead (operator kept as Reply-To)
# rather than fail + log an error on every report.
_FREE_MAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "yahoo.co.uk",
    "outlook.com", "hotmail.com", "hotmail.co.uk", "live.com", "msn.com",
    "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com",
    "gmx.com", "zoho.com",
}


def _is_free_mail(from_header: str | None) -> bool:
    if not from_header:
        return False
    addr = _addr_only(from_header).lower()
    return "@" in addr and addr.rsplit("@", 1)[1] in _FREE_MAIL_DOMAINS


# ─── customer-facing ─────────────────────────────────────────────────────

PLAN_LABELS = {"standard": "NEPOOL Operator", "comped": "NEPOOL Operator (comped)",
               "solo": "Solo", "manager": "Manager", "operator": "Operator"}


def _next_quarterly_date() -> str:
    """Return the next Jan 1/Apr 1/Jul 1/Oct 1 as a human date, e.g. 'Oct 1, 2026'."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    year = now.year
    candidates = [(year, 1), (year, 4), (year, 7), (year, 10),
                  (year + 1, 1)]
    for y, m in candidates:
        d = datetime(y, m, 1, 9, 0, tzinfo=timezone.utc)
        if d > now:
            return d.strftime(f"%b {d.day}, {d.year}")
    return "the next quarter"


def send_welcome_email(to: str, name: str, tenant_key: str, plan: str) -> bool:
    import html as _html
    plan_label = PLAN_LABELS.get(plan, "NEPOOL Operator")
    first = _html.escape(name.split()[0] if name else "there")
    install_url = EXTENSION_INSTALL_URL
    next_q = _next_quarterly_date()
    # NEPOOL-only email — post-fold its dashboard is the /accounts SPA on the
    # folded home (branding derives it; never hardcode the sunset domain).
    _dash = branding.dashboard_url("nepool")

    body_html = (
        f"<p>Your NEPOOL Operator account is live on the <strong>{_html.escape(plan_label)}</strong> plan. "
        f"You're two minutes from automatic quarterly reporting.</p>"
        f"<p><strong>Setup, one step:</strong></p>"
        f'<p style="margin:14px 0;">Open your <a href="{_dash}" style="color:#047857;">NEPOOL Operator dashboard</a>, '
        f"go to <strong>Account → Cloud Capture</strong>, and save your utility login — Green Mountain Power "
        f"or Vermont Electric Co-op, just a username and password, once. We sign in and pull your bills "
        f"automatically from there. No browser extension, nothing to install.</p>"
        f'<p style="margin-top:24px;background:#ecfdf5;border-radius:4px;padding:16px 20px;font-size:14px;color:#3a5a42;">'
        f"<strong>What happens next:</strong><br>"
        f"Once you save your login, we pull your utility bills automatically "
        f"every 6 hours in the background. Your first quarterly NEPOOL-GIS report goes "
        f"out on <strong>{next_q}</strong> — you don't need to do anything between now and then. "
        f"If you ever want to trigger a report early, there's a \"Send a report now\" button in your dashboard."
        f"</p>"
        f'<p style="margin-top:24px;background:#faedd8;border-radius:4px;padding:14px 18px;font-size:13px;color:#6b4423;border:1px solid #e6d4bd;">'
        f"<strong>Prefer to keep your utility password off our servers?</strong> Install the "
        f'<a href="{install_url}" style="color:#6b4423;">NEPOOL Operator Sync</a> Chrome extension instead — '
        f"open your dashboard once after installing and it auto-pairs (no codes to copy), then log into "
        f"your utility portal with the extension active; your password stays in your browser, never ours. "
        f"Setting up a second device later? Open the extension, click \"Enter code manually,\" and paste "
        f"your activation code: "
        f'<span style="font-family:ui-monospace,Menlo,Consolas,monospace;font-weight:700;">{tenant_key}</span>'
        f"</p>"
        f'<p style="margin-top:24px;color:#3a5a42;font-size:14px;">'
        f"Questions? Just reply — we read every email and respond same business day."
        f"</p>"
        f"<p style=\"margin-top:24px;\">— The NEPOOL Operator team</p>"
    )
    body_text = (
        f"Your account is live on the {plan_label} plan.\n\n"
        f"Setup (one step):\n\n"
        f"  Open your NEPOOL Operator dashboard ({_dash}), go to Account -> Cloud\n"
        f"  Capture, and save your utility login (Green Mountain Power or Vermont\n"
        f"  Electric Co-op) — a username and password, once. We sign in and pull\n"
        f"  your bills automatically from there. No browser extension needed.\n\n"
        f"What happens next:\n"
        f"  Once you save your login, we pull your utility bills every 6 hours in the\n"
        f"  background. Your first quarterly report goes out on {next_q}. You\n"
        f"  don't need to do anything between now and then.\n\n"
        f"Prefer to keep your utility password off our servers? Install the NEPOOL\n"
        f"Operator Sync Chrome extension instead: {install_url}\n"
        f"Open your dashboard once after installing and it auto-pairs (no codes to\n"
        f"copy), then log into your utility portal with the extension active — your\n"
        f"password stays in your browser, never ours.\n\n"
        f"Setting up a second device later? Open the extension, click \"Enter code\n"
        f"manually,\" and paste your activation code:\n"
        f"  {tenant_key}\n\n"
        f"Questions? Just reply.\n\n"
        f"— The NEPOOL Operator team"
    )
    html = render_email_skin(
        preheader="Your account is ready — one step to go live.",
        headline="NEPOOL Operator",
        intro_line=f"Welcome aboard, {first}.",
        body_html=body_html,
        cta={"label": "Open your dashboard", "url": _dash},
    )
    text = render_email_skin_text(
        headline="NEPOOL Operator",
        intro_line=f"Welcome aboard, {name.split()[0] if name else 'there'}.",
        body_text=body_text,
        cta={"label": "Open your dashboard", "url": _dash},
    )
    return _send_via_resend(
        to=to,
        subject="Welcome to NEPOOL Operator — your activation code",
        html=html,
        text=text,
    )


def send_sample_workbook_email(to: str, name: str,
                               dashboard_url: str | None = None) -> bool:
    """Email the generic demo workbook so a new operator sees what their
    quarterly reports will look like. Generates a fresh sample to a temp file
    and attaches it. Best-effort: returns False (and logs) on any failure.

    NEPOOL-only email; dashboard_url defaults to the product's branding URL
    (post-fold: arrayoperator.com/accounts) instead of a hardcoded domain."""
    import tempfile, pathlib as _p
    import html as _html
    dashboard_url = dashboard_url or branding.dashboard_url("nepool")
    # Deferred import keeps notify.py import-light and avoids any writer/db
    # import cost for the (common) code paths that never send this email.
    from .writers.demo_writer import build_demo_workbook

    first = _html.escape(name.split()[0] if name else "there")

    body_html = (
        f"<p>Hi {first},</p>"
        f"<p>Welcome aboard! Attached is a <strong>sample report</strong> so you can see "
        f"exactly what we'll send your clients each quarter — a pixel-perfect NEPOOL-GIS "
        f"generation workbook, one sheet per array, covering the last six complete "
        f"quarters with monthly MWh and REC counts.</p>"
        f"<p>This particular file uses made-up \"Demo Array\" data, but once you save your Green "
        f"Mountain Power login under <strong>Account → Cloud Capture</strong> in your dashboard "
        f"(a two-minute, one-time setup — no browser extension needed), your real arrays will "
        f"appear automatically and go out on the schedule you choose. You can manage "
        f"everything — clients, schedule, and recipients — from your "
        f'<a href="{dashboard_url}" style="color:#047857;">dashboard</a>.</p>'
        f'<p style="margin-top:24px;color:#3a5a42;font-size:14px;">Questions? Just reply — we read every email.</p>'
        f"<p style=\"margin-top:24px;\">— The NEPOOL Operator team</p>"
    )
    body_text = (
        f"Hi {name.split()[0] if name else 'there'},\n\n"
        f"Welcome aboard! Attached is a sample report so you can see exactly what we'll\n"
        f"send your clients each quarter — a pixel-perfect NEPOOL-GIS generation workbook,\n"
        f"one sheet per array, covering the last six complete quarters with monthly MWh\n"
        f"and REC counts.\n\n"
        f"This file uses made-up \"Demo Array\" data, but once you save your Green Mountain\n"
        f"Power login under Account -> Cloud Capture in your dashboard (a two-minute,\n"
        f"one-time setup — no browser extension needed), your real arrays appear\n"
        f"automatically and go out on the schedule you choose.\n\n"
        f"Manage everything at {dashboard_url}\n\n"
        f"Questions? Just reply.\n\n"
        f"— The NEPOOL Operator team"
    )
    try:
        with tempfile.TemporaryDirectory(prefix="so-sample-") as tmp:
            path = build_demo_workbook(_p.Path(tmp) / "sample.xlsx")
            return send_workbook_email(
                to=to,
                subject="Sample NEPOOL Operator report — what to expect",
                html=body_html,
                text=body_text,
                workbook_path=str(path),
                filename="sample.xlsx",
            )
    except Exception as e:  # noqa: BLE001 — never block onboarding completion
        logger.error("send_sample_workbook_email failed: %s: %s",
                     type(e).__name__, e)
        return False


def send_payment_failed_email(to: str, name: str, amount_dollars: float,
                              next_attempt_unix: int | None,
                              product: str = "nepool") -> bool:
    """Warn the customer their card was declined. Stripe will retry; we just
    want them to update the card before the retries run out. Brand-aware."""
    import html as _html
    first = _html.escape((name or "there").split()[0])
    _brand = branding.brand_name(product)
    _dash = branding.dashboard_url(product)
    _link = link_color(product)
    from datetime import datetime as _dt
    retry_line = ""
    if next_attempt_unix:
        try:
            retry_line = (
                f" Our next retry runs around "
                f"{_dt.utcfromtimestamp(next_attempt_unix):%B %d, %Y}."
            )
        except Exception:
            pass

    body_html = (
        f"<p>Hi {first},</p>"
        f"<p>We tried to charge your card <strong>${amount_dollars:.2f}</strong> for your "
        f"{_brand} subscription, but it was declined.{retry_line}</p>"
        f"<p>To keep things running, please update your card at "
        f'<a href="{_dash}/" style="color:{_link};">your {_brand} dashboard</a> — '
        f"sign in, click <strong>Manage billing</strong>, update your payment method.</p>"
        f"<p>If you don't update before our retries run out, your subscription will be "
        f"canceled.</p>"
        f"<p>Questions or need help? Just reply.</p>"
        f"<p style=\"margin-top:24px;\">— {_brand}</p>"
    )
    body_text = (
        f"Hi {(name or 'there').split()[0]},\n\n"
        f"We tried to charge your card ${amount_dollars:.2f} for "
        f"{_brand}, but it was declined.{retry_line}\n\n"
        f"Update your card at {_dash}/ — sign in, click Manage billing.\n\n"
        f"Questions? Just reply.\n\n— {_brand}"
    )
    html = render_email_skin(
        preheader="Your subscription payment was declined — please update your card.",
        headline="Payment issue on your account",
        intro_line=f"We were unable to charge ${amount_dollars:.2f} for your subscription.",
        body_html=body_html,
        cta={"label": "Update payment method", "url": f"{_dash}/"},
        product=product,
    )
    text = render_email_skin_text(
        headline="Payment issue on your account",
        intro_line=f"We were unable to charge ${amount_dollars:.2f} for your subscription.",
        body_text=body_text,
        cta={"label": "Update payment method", "url": f"{_dash}/"},
        product=product,
    )
    return _send_via_resend(
        to=to,
        subject=f"Your {_brand} payment was declined",
        html=html,
        text=text,
        product=product,
    )


def send_trial_charge_failed_email(
    to: str,
    name: str,
    dashboard_url: str | None = None,
    product: str = "nepool",
) -> bool:
    """Notify operator their card was declined when we tried to activate their
    subscription at trial end. Different from send_payment_failed_email —
    no retry timeline, and the context is the trial-end charge specifically."""
    import html as _html
    first = _html.escape((name or "there").split()[0])
    dashboard_url = dashboard_url or branding.dashboard_url(product)
    _brand = branding.brand_name(product)
    _link = link_color(product)
    _what = "watching your arrays stays paused" if product == "array_operator" else "reports stay paused"

    body_html = (
        f"<p>Hi {first},</p>"
        f"<p>Your 14-day free trial just ended, and we tried to charge the card you "
        f"saved at signup — but it was declined.</p>"
        f"<p>Your account is paused until your card is updated.</p>"
        f"<p>To get back up and running, please update your payment method at "
        f'<a href="{dashboard_url}" style="color:{_link};">your {_brand} dashboard</a> — '
        f"sign in, click <strong>Manage billing</strong>, update your payment method.</p>"
        f"<p>Questions or need help? Just reply.</p>"
        f"<p style=\"margin-top:24px;\">— {_brand}</p>"
    )
    body_text = (
        f"Hi {(name or 'there').split()[0]},\n\n"
        f"Your 14-day free trial just ended, and we tried to charge the card you saved at signup "
        f"— but it was declined.\n\n"
        f"Your account is paused until your card is updated.\n\n"
        f"Update your payment method at {dashboard_url} — sign in, click Manage billing.\n\n"
        f"Questions or need help? Just reply.\n\n— {_brand}"
    )
    html = render_email_skin(
        preheader="Your card was declined at trial end — update to stay on.",
        headline="Card declined at trial end",
        intro_line="Update your payment method to activate your subscription.",
        body_html=body_html,
        cta={"label": "Update payment method", "url": dashboard_url},
        product=product,
    )
    text = render_email_skin_text(
        headline="Card declined at trial end",
        intro_line="Update your payment method to activate your subscription.",
        body_text=body_text,
        cta={"label": "Update payment method", "url": dashboard_url},
        product=product,
    )
    return _send_via_resend(
        to=to,
        subject=f"Card declined when activating your {_brand} subscription",
        html=html,
        text=text,
        product=product,
    )


def send_trial_welcome_email(
    to: str,
    name: str,
    trial_end_iso_date: str,
    dashboard_url: str | None = None,
    product: str = "nepool",
) -> bool:
    """Welcome email sent immediately after onboarding completes. No-card reality:
    the trial is live with no payment method on file. Product-aware — Array
    Operator owners get owner-side copy (per-kWh, connect arrays, no extension),
    NEPOOL operators get verifier-side copy (clients, GMP, $250+$15/array)."""
    import html as _html
    first = _html.escape((name or "there").split()[0])
    trial_end_escaped = _html.escape(trial_end_iso_date)
    _brand = branding.brand_name(product)
    _link = link_color(product)
    _pricing = branding.pricing_blurb(product)
    dashboard_url = dashboard_url or branding.dashboard_url(product)

    if product == "array_operator":
        # ── Array Operator (owner-side) ──────────────────────────────────────
        body_html = (
            f"<p>Hi {first},</p>"
            f"<p>Your Array Operator account is live, and your <strong>14-day trial "
            f"has started — no card required.</strong> Your agent is already watching "
            f"every panel: weather-normalized, per-inverter, in dollars.</p>"
            f"<p>From here on, we'll catch a quiet underperformer the day it starts, "
            f"draft the warranty claim when a panel dies, and show you what your array "
            f"is really worth — in plain language, not installer jargon.</p>"
            f"<p>One thing worth doing while the trial runs:</p>"
            f'<ul style="padding-left:20px;">'
            f'<li style="margin-bottom:10px;"><strong>Connect the rest of your fleet</strong> — '
            f'<a href="{dashboard_url}" style="color:{_link};">open your dashboard</a> '
            f"and add any other arrays or inverter brands so your whole portfolio is watched.</li>"
            f"</ul>"
            f"<p>When your trial ends on <strong>{trial_end_escaped}</strong>, add a card "
            f"to stay on — Array Operator is {_pricing}. No card, no charge: we'll just "
            f"pause and hold all your data until you're ready.</p>"
            f'<p style="margin-top:24px;font-size:14px;opacity:.8;">Questions? Just reply — a real person reads every email.</p>'
            f"<p style=\"margin-top:24px;\">— Array Operator</p>"
        )
        body_text = (
            f"Hi {(name or 'there').split()[0]},\n\n"
            f"Your Array Operator account is live, and your 14-day trial has started — "
            f"no card required. Your agent is already watching every panel: "
            f"weather-normalized, per-inverter, in dollars.\n\n"
            f"We'll catch a quiet underperformer the day it starts, draft the warranty "
            f"claim when a panel dies, and show you what your array is really worth.\n\n"
            f"While the trial runs, connect the rest of your fleet: open your dashboard "
            f"at {dashboard_url} and add any other arrays or inverter brands.\n\n"
            f"When your trial ends on {trial_end_iso_date}, add a card to stay on — "
            f"Array Operator is {_pricing}. No card, no charge: we'll pause and hold "
            f"all your data until you're ready.\n\n"
            f"Questions? Just reply.\n\n— Array Operator"
        )
        preheader = "Your Array Operator trial has started — no card needed today."
        subject = "Welcome to Array Operator — your 14-day trial has started"
    else:
        # ── NEPOOL Operator (verifier-side) ──────────────────────────────────
        body_html = (
            f"<p>Hi {first},</p>"
            f"<p>Your 14-day trial is live — <strong>no card required.</strong> "
            f"Add a payment method whenever you're ready, and we'll remind you a few "
            f"days before the trial ends so reports keep flowing.</p>"
            f"<p>Two things to do while the trial runs so you're ready when reports start going out:</p>"
            f'<ol style="padding-left:20px;">'
            f'<li style="margin-bottom:12px;"><strong>Add your clients</strong> — '
            f'<a href="{dashboard_url}" style="color:{_link};">open your dashboard</a> '
            f"and create a client for each solar subscriber you manage.</li>"
            f'<li style="margin-bottom:12px;"><strong>Add each client\'s NEPOOL arrays</strong> — '
            f"or sign into Green Mountain Power once and we'll auto-detect them.</li>"
            f"</ol>"
            f"<p>When your trial ends on <strong>{trial_end_escaped}</strong>, add a card "
            f"from the Accounts tab to keep your reports going — it's {_pricing}. No card, "
            f"no charge: we'll just pause reports and hold all your data until you're ready.</p>"
            f'<p style="margin-top:24px;font-size:14px;opacity:.8;">Questions? Just reply — a real person reads every email.</p>'
            f"<p style=\"margin-top:24px;\">— NEPOOL Operator</p>"
        )
        body_text = (
            f"Hi {(name or 'there').split()[0]},\n\n"
            f"Your 14-day trial is live — no card required. Add a payment method "
            f"whenever you're ready, and we'll remind you a few days before the trial "
            f"ends so reports keep flowing.\n\n"
            f"Two things to do while the trial runs so you're ready when reports start going out:\n\n"
            f"1. Add your clients — open your dashboard at {dashboard_url} and create a client "
            f"for each solar subscriber you manage.\n\n"
            f"2. Add each client's NEPOOL arrays — or sign into Green Mountain Power once "
            f"and we'll auto-detect them.\n\n"
            f"When your trial ends on {trial_end_iso_date}, add a card from the Accounts tab "
            f"to keep your reports going — {_pricing}. No card, no charge: we'll just pause "
            f"reports and hold all your data until you're ready.\n\n"
            f"Questions? Just reply — a real person reads every email.\n\n— NEPOOL Operator"
        )
        preheader = "Your NEPOOL Operator trial has started — no card needed today."
        subject = "Welcome to NEPOOL Operator — your 14-day trial has started"

    html = render_email_skin(
        preheader=preheader,
        intro_line="Welcome — your 14-day trial has started.",
        body_html=body_html,
        cta={"label": "Open your dashboard", "url": dashboard_url},
        product=product,
    )
    text = render_email_skin_text(
        intro_line="Welcome — your 14-day trial has started.",
        body_text=body_text,
        cta={"label": "Open your dashboard", "url": dashboard_url},
        product=product,
    )
    return _send_via_resend(to=to, subject=subject, html=html, text=text, product=product)


def send_trial_paused_no_card_email(
    to: str,
    name: str,
    dashboard_url: str | None = None,
    product: str = "nepool",
) -> bool:
    """Trial ended with no card on file — the account is paused (read-only).
    Tell the operator nothing was deleted and how to resume."""
    import html as _html
    first = _html.escape((name or "there").split()[0])
    dashboard_url = dashboard_url or branding.dashboard_url(product)
    _brand = branding.brand_name(product)
    _link = link_color(product)
    _pricing = branding.pricing_blurb(product)
    _ao = product == "array_operator"
    _resume = "we resume watching your arrays" if _ao else "your reports pick right back up"
    _paused_what = ("you can still see your whole fleet and its history, but we've paused "
                    "the live alerts and reports") if _ao else \
                   ("you can still see all your clients, arrays, and past reports, but "
                    "we've paused sending new ones")

    body_html = (
        f"<p>Hi {first},</p>"
        f"<p>Your trial ended. Add a payment method from your dashboard to resume — "
        f"we've held all your data, and <strong>nothing is deleted.</strong></p>"
        f"<p>Until you add a card, your account is read-only: {_paused_what}.</p>"
        f'<p>Add a card from the <a href="{dashboard_url}" style="color:{_link};">Accounts '
        f"tab</a> and {_resume} — {_pricing}.</p>"
        f"<p>Questions? Just reply — a real person reads every email.</p>"
        f"<p style=\"margin-top:24px;\">— {_brand}</p>"
    )
    body_text = (
        f"Hi {(name or 'there').split()[0]},\n\n"
        f"Your trial ended. Add a payment method from your dashboard to resume. "
        f"We've held all your data — nothing is deleted.\n\n"
        f"Until you add a card, your account is read-only.\n\n"
        f"Add a card from the Accounts tab at {dashboard_url} — {_pricing} — "
        f"and {_resume}.\n\n"
        f"Questions? Just reply.\n\n— {_brand}"
    )
    html = render_email_skin(
        preheader="Your trial ended — add a card to stay on. Nothing was deleted.",
        headline="Add a card to stay on",
        intro_line="Your trial ended — we've held all your data.",
        body_html=body_html,
        cta={"label": "Add a payment method", "url": dashboard_url},
        product=product,
    )
    text = render_email_skin_text(
        headline="Add a card to stay on",
        intro_line="Your trial ended — we've held all your data.",
        body_text=body_text,
        cta={"label": "Add a payment method", "url": dashboard_url},
        product=product,
    )
    return _send_via_resend(
        to=to,
        subject=f"Add a card to stay on {_brand}",
        html=html,
        text=text,
        product=product,
    )


def send_trial_ending_no_card_reminder_email(
    to: str,
    name: str,
    trial_end_date: str,
    dashboard_url: str | None = None,
    product: str = "nepool",
) -> bool:
    """Sent ~3 days before a no-card trial ends. Nudge the operator to add a card
    so they don't get paused when the trial expires."""
    import html as _html
    first = _html.escape((name or "there").split()[0])
    dashboard_url = dashboard_url or branding.dashboard_url(product)
    end_escaped = _html.escape(trial_end_date)
    _brand = branding.brand_name(product)
    _link = link_color(product)
    _pricing = branding.pricing_blurb(product)
    _keep = "keep your fleet watched" if product == "array_operator" else "keep your reports flowing"
    _pause = "we'll pause the live alerts and reports" if product == "array_operator" else "we'll pause reports"

    body_html = (
        f"<p>Hi {first},</p>"
        f"<p>Your free trial ends on <strong>{end_escaped}</strong>. Add a card to "
        f"{_keep} — without one, {_pause} when the trial ends (your data stays safe, "
        f"nothing is deleted).</p>"
        f'<p>It takes a minute from the <a href="{dashboard_url}" style="color:{_link};">'
        f"Accounts tab</a> — {_pricing}, charged after the trial ends.</p>"
        f"<p>Questions? Just reply.</p>"
        f"<p style=\"margin-top:24px;\">— {_brand}</p>"
    )
    body_text = (
        f"Hi {(name or 'there').split()[0]},\n\n"
        f"Your free trial ends on {trial_end_date}. Add a card to {_keep} — without "
        f"one, {_pause} when the trial ends (your data stays safe, nothing is deleted).\n\n"
        f"Add a card from the Accounts tab at {dashboard_url} — {_pricing}, charged "
        f"after the trial ends.\n\n"
        f"Questions? Just reply.\n\n— {_brand}"
    )
    html = render_email_skin(
        preheader=f"Your trial ends {trial_end_date} — add a card to stay on.",
        headline="Add a card to stay on",
        intro_line=f"Your free trial ends on {trial_end_date}.",
        body_html=body_html,
        cta={"label": "Add a payment method", "url": dashboard_url},
        product=product,
    )
    text = render_email_skin_text(
        headline="Add a card to stay on",
        intro_line=f"Your free trial ends on {trial_end_date}.",
        body_text=body_text,
        cta={"label": "Add a payment method", "url": dashboard_url},
        product=product,
    )
    return _send_via_resend(
        to=to,
        subject=f"Add a card to stay on {_brand}",
        html=html,
        text=text,
        product=product,
    )


def send_cancellation_email(to: str, name: str,
                             cancel_date: "datetime | None" = None,
                             product: str = "nepool") -> bool:
    import html as _html
    from datetime import datetime, timedelta
    first = _html.escape((name or "there").split()[0])
    _brand = branding.brand_name(product)
    _link = link_color(product)
    _signup = f"{branding.app_url(product)}/onboarding"
    base = cancel_date if cancel_date is not None else datetime.utcnow()
    purge_date = base + timedelta(days=30)
    purge_str = purge_date.strftime(f"%B {purge_date.day}, {purge_date.year}")

    body_html = (
        f"<p>Hi {first},</p>"
        f"<p>Your {_brand} subscription has been canceled. "
        f"You won't be charged again, and we'll stop sending automatic reports.</p>"
        f"<p>Your historical data is still in our system. "
        f"You'll have access to your account for 30 days — download "
        f"anything you need before <strong>{purge_str}</strong>. After that, your "
        f"data is permanently deleted.</p>"
        f"<p>If you change your mind, sign up again any time at "
        f'<a href="{_signup}" style="color:{_link};">{_brand}</a> — '
        f"we'll restore your account automatically.</p>"
        f"<p>If this cancellation was a mistake, or you'd like to share why "
        f"you're leaving, just reply. We read every email.</p>"
        f"<p>Thank you for being a customer.</p>"
        f"<p style=\"margin-top:24px;\">— {_brand}</p>"
    )
    body_text = (
        f"Hi {(name or 'there').split()[0]},\n\n"
        f"Your {_brand} subscription is canceled. "
        f"We'll stop sending reports and won't charge you again.\n\n"
        f"Your historical data is still in our system. You'll have access to your "
        f"account for 30 days — download anything you need before "
        f"{purge_str}. After that, your data is permanently deleted.\n\n"
        f"If you change your mind, sign up at {_signup} — "
        f"we'll restore your account automatically.\n\n"
        f"Questions or feedback? Just reply.\n\n— {_brand}"
    )
    html = render_email_skin(
        preheader=f"Your subscription is canceled — download your data before {purge_str}.",
        headline="Subscription canceled",
        intro_line="You won't be charged again. Reports have stopped.",
        body_html=body_html,
        cta={"label": "Sign up again", "url": _signup},
        product=product,
    )
    text = render_email_skin_text(
        headline="Subscription canceled",
        intro_line="You won't be charged again. Reports have stopped.",
        body_text=body_text,
        cta={"label": "Sign up again", "url": _signup},
        product=product,
    )
    return _send_via_resend(
        to=to,
        subject=f"Your {_brand} subscription is canceled",
        html=html,
        text=text,
        product=product,
    )


def send_add_first_array_email(to: str, name: str,
                               dashboard_url: str | None = None,
                               product: str = "nepool") -> bool:
    """Trial extended 3 more days — operator has no arrays yet. Product-aware:
    brand, dashboard link, skin and the billing line follow the TENANT's product
    (an Array Operator owner was previously getting NEPOOL-branded copy)."""
    import html as _html
    first = _html.escape((name or "there").split()[0])
    _brand = branding.brand_name(product)
    _link = link_color(product)
    dashboard_url = dashboard_url or branding.dashboard_url(product)
    if product == "array_operator":
        _billing_html = (
            "<p>Once your trial ends, billing simply follows what your arrays "
            "generate — nothing connected, nothing charged, but nothing watched "
            "either.</p>")
    else:
        _billing_html = (
            "<p>Once your trial ends, we'll bill you based on the arrays that are "
            "there. If you still have zero, we'll charge the 1-array minimum.</p>")

    body_html = (
        f"<p>Hi {first},</p>"
        f"<p>You signed up for {_brand} but haven't added any arrays yet. "
        f"We've extended your trial by 3 more days so you have time to finish setup.</p>"
        f'<p>Head to your <a href="{dashboard_url}" style="color:{_link};">dashboard</a>, open '
        f"<strong>Account → Cloud Capture</strong>, and save your utility login — we'll pull your "
        f"arrays automatically from there. No browser extension needed (prefer to keep your "
        f"password off our servers? the free Chrome extension still works too).</p>"
        f"{_billing_html}"
        f"<p>Questions? Just reply — we read every email.</p>"
        f"<p style=\"margin-top:24px;\">— {_brand}</p>"
    )
    body_text = (
        f"Hi {(name or 'there').split()[0]},\n\n"
        f"You signed up for {_brand} but haven't added any arrays yet. "
        f"We've extended your trial by 3 more days.\n\n"
        f"Head to {dashboard_url} to finish setup.\n\n"
        f"Questions? Just reply.\n\n— {_brand}"
    )
    html = render_email_skin(
        preheader="Trial extended 3 days — add your first array before it ends.",
        headline="Add your first array",
        intro_line="Your trial has been extended by 3 days.",
        body_html=body_html,
        cta={"label": "Open dashboard", "url": dashboard_url},
        product=product,
    )
    text = render_email_skin_text(
        headline="Add your first array",
        intro_line="Your trial has been extended by 3 days.",
        body_text=body_text,
        cta={"label": "Open dashboard", "url": dashboard_url},
        product=product,
    )
    return _send_via_resend(
        to=to,
        subject="Add your first array — trial extended 3 days",
        html=html,
        text=text,
        product=product,
    )


def send_trial_charged_email(to: str, name: str, array_count: int,
                              amount_dollars: float,
                              product: str = "nepool") -> bool:
    """Trial ended and subscription created — confirm what was charged."""
    import html as _html
    first = _html.escape((name or "there").split()[0])
    _brand = branding.brand_name(product)
    _dash = branding.dashboard_url(product)
    _link = link_color(product)
    if product == "array_operator":
        _for = "for the energy your arrays generated this period"
        _continue = ("You're all set — your agent keeps watching every panel, and your "
                     "next invoice tracks the kWh your fleet actually makes.")
    else:
        plural = "array" if array_count == 1 else "arrays"
        _for = f"for {array_count} {plural}"
        _continue = ("You're all set — reports will continue running automatically on "
                     "your schedule. As you add or remove arrays, your next invoice "
                     "will update to match.")

    body_html = (
        f"<p>Hi {first},</p>"
        f"<p>Your 14-day trial just ended and your card was charged "
        f"<strong>${amount_dollars:.2f}</strong> {_for}.</p>"
        f"<p>{_continue}</p>"
        f'<p>Manage your account at <a href="{_dash}" style="color:{_link};">your {_brand} dashboard</a>.</p>'
        f"<p>Questions? Just reply.</p>"
        f"<p style=\"margin-top:24px;\">— {_brand}</p>"
    )
    body_text = (
        f"Hi {(name or 'there').split()[0]},\n\n"
        f"Your trial ended and your card was charged ${amount_dollars:.2f} {_for}.\n\n"
        f"Manage your account at {_dash}\n\n"
        f"Questions? Just reply.\n\n— {_brand}"
    )
    html = render_email_skin(
        preheader=f"Your ${amount_dollars:.2f} charge was successful — subscription active.",
        headline="Subscription active",
        intro_line=f"Your trial ended and your card was charged ${amount_dollars:.2f}.",
        body_html=body_html,
        cta={"label": "Manage your account", "url": _dash},
        product=product,
    )
    text = render_email_skin_text(
        headline="Subscription active",
        intro_line=f"Your trial ended and your card was charged ${amount_dollars:.2f}.",
        body_text=body_text,
        cta={"label": "Manage your account", "url": _dash},
        product=product,
    )
    return _send_via_resend(
        to=to,
        subject=f"Charged ${amount_dollars:.2f} — {_brand} subscription active",
        html=html,
        text=text,
        product=product,
    )


def send_gmp_reauth_needed_email(to: str, name: str, product: str = "nepool") -> bool:
    """Notify an operator that we can't auto-refresh their GMP session and
    they need to log in once to reconnect. Product-aware: brand + From address
    follow the TENANT's product so an Array Operator owner never gets a
    NEPOOL-branded email from admin@nepooloperator.com (Ford 2026-07-12)."""
    import html as _html
    first = _html.escape((name or "there").split()[0])
    gmp_url = "https://greenmountainpower.com/account/login/"
    _brand = branding.brand_name(product)
    _brand_h = _html.escape(_brand)

    body_html = (
        f"<p>Hi {first},</p>"
        f"<p>We're having trouble automatically refreshing your Green Mountain Power "
        f"session. This usually means the session was revoked (e.g. a password change).</p>"
        f"<p>Please log into "
        f'<a href="{gmp_url}" style="color:#047857;">greenmountainpower.com</a> '
        f"once — the extension will capture a fresh session and automatic bill pulls "
        f"will resume immediately.</p>"
        f"<p>Questions? Just reply.</p>"
        f"<p style=\"margin-top:24px;\">— {_brand_h}</p>"
    )
    body_text = (
        f"Hi {(name or 'there').split()[0]},\n\n"
        f"We're having trouble automatically refreshing your Green Mountain Power session. "
        f"This usually means the session was revoked (e.g. a password change).\n\n"
        f"Please log into {gmp_url} once — the extension "
        f"will capture a fresh session and automatic bill pulls will resume.\n\n"
        f"Questions? Just reply.\n\n— {_brand}"
    )
    html = render_email_skin(
        preheader="Your Green Mountain Power session needs reconnecting.",
        headline="Action needed: reconnect your GMP account",
        intro_line="Log in once to restore automatic bill pulls.",
        body_html=body_html,
        cta={"label": "Log in to greenmountainpower.com", "url": gmp_url},
    )
    text = render_email_skin_text(
        headline="Action needed: reconnect your GMP account",
        intro_line="Log in once to restore automatic bill pulls.",
        body_text=body_text,
        cta={"label": "Log in to greenmountainpower.com", "url": gmp_url},
    )
    return _send_via_resend(
        to=to,
        subject="Action needed: reconnect your Green Mountain Power account",
        html=html,
        text=text,
        product=product,
    )


def send_coop_reauth_needed_email(to: str, name: str, utility_name: str,
                                  portal_url: str, product: str = "nepool") -> bool:
    """Notify an operator that their co-op (SmartHub) session has died and
    server-side generation pulls stopped — one portal login restores them.
    The co-op analog of send_gmp_reauth_needed_email. Product-aware: brand +
    From address follow the TENANT's product so an Array Operator owner never
    gets a NEPOOL-branded email from admin@nepooloperator.com (Ford 2026-07-12,
    who received exactly this for his anna800 AO tenant's VEC account)."""
    import html as _html
    first = _html.escape((name or "there").split()[0])
    util = _html.escape(utility_name or "your utility")
    _brand = branding.brand_name(product)
    _brand_h = _html.escape(_brand)

    body_html = (
        f"<p>Hi {first},</p>"
        f"<p>Your {util} session has expired, so we can no longer pull your daily "
        f"generation data automatically.</p>"
        f"<p>Please log into "
        f'<a href="{portal_url}" style="color:#047857;">{_html.escape(portal_url)}</a> '
        f"once — the extension will capture a fresh session and automatic pulls "
        f"will resume that night.</p>"
        f"<p>Questions? Just reply.</p>"
        f"<p style=\"margin-top:24px;\">— {_brand_h}</p>"
    )
    body_text = (
        f"Hi {(name or 'there').split()[0]},\n\n"
        f"Your {utility_name} session has expired, so we can no longer pull your "
        f"daily generation data automatically.\n\n"
        f"Please log into {portal_url} once — the extension will capture a fresh "
        f"session and automatic pulls will resume that night.\n\n"
        f"Questions? Just reply.\n\n— {_brand}"
    )
    html = render_email_skin(
        preheader=f"Your {utility_name} session needs reconnecting.",
        headline=f"Action needed: reconnect your {utility_name} account",
        intro_line="Log in once to restore automatic generation pulls.",
        body_html=body_html,
        cta={"label": f"Log in to {utility_name}", "url": portal_url},
    )
    text = render_email_skin_text(
        headline=f"Action needed: reconnect your {utility_name} account",
        intro_line="Log in once to restore automatic generation pulls.",
        body_text=body_text,
        cta={"label": f"Log in to {utility_name}", "url": portal_url},
    )
    return _send_via_resend(
        to=to,
        subject=f"Action needed: reconnect your {utility_name} account",
        html=html,
        text=text,
        product=product,
    )


def send_connect_cloud_capture_email(
    to: str, name: str, utility_name: str, product: str = "nepool"
) -> bool:
    """Invite an operator to connect Cloud Capture for a utility whose old
    session-based pull has died with NO stored credential to fall back on.

    Distinct from send_gmp_reauth_needed_email / send_coop_reauth_needed_email:
    those assume a browser extension is what rescues the session, which is only
    true in device mode. This is for the confirmed real case — a tenant marked
    capture_mode='cloud' who never actually saved a password, so there is
    nothing for the system to retry. The honest ask is a one-time two-minute
    setup, not a "your session broke" alarm, so the framing here is calm and
    invitational rather than "Action needed": nothing is on fire, an owner who
    ignores this loses nothing they had, and the copy says so.

    CTA is the OWNER'S OWN dashboard (where Cloud Capture lives), unlike the
    two functions above whose CTA is the utility's own portal — visiting
    greenmountainpower.com does not create a Cloud Capture credential."""
    import html as _html
    first = _html.escape((name or "there").split()[0])
    util = _html.escape(utility_name or "your utility")
    _brand = branding.brand_name(product)
    _brand_h = _html.escape(_brand)
    _dash = branding.dashboard_url(product)

    body_html = (
        f"<p>Hi {first},</p>"
        f"<p>Automatic {util} bill pulls have stopped for this account, and there's no "
        f"login saved for us to retry with — so nothing is going to fix itself here.</p>"
        f"<p>It's a two-minute, one-time setup: open Account → Cloud Capture and save your "
        f"{util} username and password. We'll take it from there — no browser extension, "
        f"nothing to remember afterward.</p>"
        f"<p>If you'd rather keep doing it by hand, that's fine too — you can always add "
        f"bills yourself; this is just the faster way.</p>"
        f"<p>Questions? Just reply.</p>"
        f"<p style=\"margin-top:24px;\">— {_brand_h}</p>"
    )
    body_text = (
        f"Hi {(name or 'there').split()[0]},\n\n"
        f"Automatic {utility_name} bill pulls have stopped for this account, and there's "
        f"no login saved for us to retry with — so nothing is going to fix itself here.\n\n"
        f"It's a two-minute, one-time setup: open Account -> Cloud Capture and save your "
        f"{utility_name} username and password. We'll take it from there.\n\n"
        f"If you'd rather keep doing it by hand, that's fine too.\n\n"
        f"Questions? Just reply.\n\n— {_brand}"
    )
    html = render_email_skin(
        preheader=f"Turn on automatic {utility_name} bill pulls — two minutes, one time.",
        headline=f"Turn on automatic {utility_name} bill pulls",
        intro_line="A one-time setup — no browser extension needed.",
        body_html=body_html,
        cta={"label": f"Open {_brand}", "url": _dash},
    )
    text = render_email_skin_text(
        headline=f"Turn on automatic {utility_name} bill pulls",
        intro_line="A one-time setup — no browser extension needed.",
        body_text=body_text,
        cta={"label": f"Open {_brand}", "url": _dash},
    )
    return _send_via_resend(
        to=to,
        subject=f"Turn on automatic {utility_name} bill pulls",
        html=html,
        text=text,
        product=product,
    )


# ─── warranty claims (Array Operator) ────────────────────────────────────

def send_warranty_claim_email(
    to: str,
    subject: str,
    body_text: str,
    *,
    reply_to: str | None = None,
    from_name: str | None = None,
) -> bool:
    """Send one auto-drafted warranty/service claim.

    `body_text` is the plain-text claim the engine composed (manufacturer
    address, evidence, peer-index, lost-value). We wrap it in a light monospace
    HTML shell so it's readable in any client but stays copy-paste faithful, and
    set Reply-To to the owner so the manufacturer's reply reaches THEM, not us,
    even when we send from the platform From address.
    """
    html = (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='color-scheme' content='light only'>"
        "<meta name='supported-color-schemes' content='light'>"
        "<style>:root{color-scheme:light only;supported-color-schemes:light;}</style></head>"
        "<body bgcolor='#ffffff' style='margin:0;padding:0;background:#ffffff;color-scheme:light only;'>"
        "<div style='font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13px;"
        "background:#f8fafc;padding:18px 22px;border-left:3px solid #2563eb;max-width:680px;'>"
        f"<pre style='margin:0;white-space:pre-wrap;color:#0f172a;'>{_escape(body_text)}</pre>"
        "</div></body></html>"
    )
    from_addr = None
    if from_name:
        from_addr = f"{from_name} <{_addr_only(FROM_ADDRESS)}>"
    return _send_via_resend(
        to=to,
        subject=subject,
        html=html,
        text=body_text,
        from_addr=from_addr,
        reply_to=reply_to,
    )


def send_repair_sms(to: str, body: str) -> bool:
    """Optional Twilio SMS for O&M check-ins.

    Requires TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER.
    Returns True only when Twilio accepts the message. Callers should treat
    False as "use sms: URI fallback" rather than a hard failure.
    """
    sid = (os.getenv("TWILIO_ACCOUNT_SID") or "").strip()
    token = (os.getenv("TWILIO_AUTH_TOKEN") or "").strip()
    from_num = (os.getenv("TWILIO_FROM_NUMBER") or "").strip()
    if not (sid and token and from_num):
        return False
    to = (to or "").strip()
    body = (body or "").strip()
    if not to or not body:
        return False
    try:
        import base64
        import urllib.parse
        data = urllib.parse.urlencode({
            "To": to,
            "From": from_num,
            "Body": body[:1500],
        }).encode()
        req = urllib.request.Request(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
            data=data,
            method="POST",
        )
        auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
        req.add_header("Authorization", f"Basic {auth}")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= getattr(resp, "status", 200) < 300
    except Exception as exc:
        logger.warning("twilio sms failed: %s", exc)
        return False


# Energy Agent mailbox — From AND Reply-To MUST be the same address.
# Otherwise "Reply" in Gmail/Outlook often goes to From and never hits inbound.
# Domain: agent.arrayoperator.com (Resend send + receive). Override REPAIR_MAIL_FROM.
REPAIR_MAIL_FROM = os.getenv(
    "REPAIR_MAIL_FROM",
    "Energy Agent <repairs@agent.arrayoperator.com>",
)


def send_repair_checkin_email(
    to: str,
    subject: str,
    body_text: str,
    *,
    reply_to: str | None = None,
    from_name: str | None = None,
    message_id: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    cc: list[str] | str | None = None,
) -> bool:
    """O&M / installer status check-in for a repair ticket.

    Plain professional text (no brand chrome). From and Reply-To are identical
    Energy Agent addresses so Reply goes back into the agent inbox.

    `cc` makes the thread three-way — normally the site owner, once the agent has
    judged that the tech said something only the owner can answer. It is a real
    CC (not BCC) on purpose: everyone on the thread can see who else is on it,
    which is what keeps the conversation honest.
    """
    # TEXT ONLY — no HTML part at all. This used to send an HTML mirror styled
    # `font-family: Georgia, "Times New Roman", serif`, which is why these read
    # as a pre-rendered document on desktop Gmail rather than as mail a person
    # typed: Gmail honoured our serif stack instead of the reader's own font.
    # Mobile looked cleaner only because it fell back differently.
    #
    # A repair thread is a human conversation with a crew — and now, once the
    # owner is CC'd, a three-way one — so it should arrive looking exactly like
    # every other plain email in the thread. Do NOT reintroduce an HTML part
    # here: any styling we send is styling the recipient did not choose, and it
    # is what made these look machine-generated.
    html = ""
    from_addr = REPAIR_MAIL_FROM
    # Hard rule: Reply-To == From (ignore mismatched reply_to / env split)
    same = from_addr
    thread_headers = {}
    if message_id:
        thread_headers["Message-ID"] = message_id
    if in_reply_to:
        thread_headers["In-Reply-To"] = in_reply_to
    if references:
        thread_headers["References"] = references
    return _send_via_resend(
        to=to,
        subject=subject,
        html=html,
        text=body_text,
        from_addr=from_addr,
        reply_to=same,
        cc=cc or None,
        headers=thread_headers or None,
        product="array_operator",
    )


# ─── internal ───────────────────────────────────────────────────────────

# Subject prefix for internal alerts. The product is Array Operator
# (arrayoperator.com) — "NEPOOL Operator" was the pre-rename brand and stayed
# hardcoded here, so every ops alert about Array Operator arrived wearing the
# wrong name. Env-overridable for the NEPOOL-branded deploy.
ALERT_SUBJECT_PREFIX = (os.getenv("INTERNAL_ALERT_PREFIX") or "Array Operator").strip()

# Durable, cross-process alert dedupe. WHY (2026-09-18): the Dyson Swarm inbox
# held 3,136 internal alerts in 60 days, 882 of them the SAME vault-decrypt line.
# Callers that throttle (api/crypto._maybe_alert) keep their cooldown in a
# process-local dict, so every short-lived harvester/script process starts with
# a clean slate and the cooldown buys nothing. The choke point is the only place
# that can see across processes, so the throttle belongs here — backed by
# email_archive, which is already the durable record of what we sent.
ALERT_THROTTLE_MIN = float(os.getenv("INTERNAL_ALERT_THROTTLE_MIN") or "60")
_suppressed_since_send: dict[str, int] = {}
_suppress_lock = threading.Lock()


def _alert_dedupe_key(subject: str, body: str) -> str:
    """Identity of a repeated alert: subject + body with volatile numbers and
    ids masked. Two different tenants produce different bodies and are NOT
    collapsed; the identical line repeating every 6 minutes is."""
    blob = (subject or "") + "\n" + (body or "")[:400]
    blob = re.sub(r"\b[0-9a-f]{8,}\b", "#", blob.lower())
    blob = re.sub(r"\d+", "#", blob)
    return re.sub(r"\s+", " ", blob).strip()[:300]


def _dt_now_utc():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _alert_recently_sent(key: str, window_min: float) -> bool:
    """True if an alert with this identity already went out inside the window.

    Fail-OPEN: any error here sends the email. Never swallow an alert to be
    tidy — that is the self-sabotage the email archive exists to prevent."""
    try:
        from datetime import timedelta
        from sqlalchemy import select as _select
        from .db import SessionLocal
        from .email_archive import EmailArchive
        cutoff = _dt_now_utc() - timedelta(minutes=window_min)
        with SessionLocal() as db:
            rows = db.execute(
                _select(EmailArchive.subject, EmailArchive.body_text)
                .where(EmailArchive.to_email == (INTERNAL_ALERT_TO or "").lower(),
                       EmailArchive.created_at >= cutoff)
                .order_by(EmailArchive.created_at.desc())
                .limit(200)
            ).all()
        for subj, btxt in rows:
            stripped = re.sub(r"^\[[^\]]+\]\s*", "", subj or "")
            if _alert_dedupe_key(stripped, btxt or "") == key:
                return True
    except Exception:
        logger.debug("alert dedupe check failed — sending", exc_info=True)
    return False


def send_internal_alert(subject: str, body: str, to: str | None = None,
                        throttle_min: float | None = None) -> bool:
    """Plain-text notification to ourselves. Used for new signups + errors.
    Kept intentionally simple — Ford reads these on his phone at 2am.

    Identical alerts inside ALERT_THROTTLE_MIN are suppressed (see
    _alert_dedupe_key); the next one that goes out says how many it stands for,
    so a storm is one honest email rather than four hundred — or a silence.

    `to` overrides the default INTERNAL_ALERT_TO recipient — e.g. the new-signup
    alert Ford wants delivered to his gmail rather than the dysonswarm address."""
    window = ALERT_THROTTLE_MIN if throttle_min is None else float(throttle_min)
    key = _alert_dedupe_key(subject, body)
    if window > 0 and not to and _alert_recently_sent(key, window):
        with _suppress_lock:
            _suppressed_since_send[key] = _suppressed_since_send.get(key, 0) + 1
            n = _suppressed_since_send[key]
        logger.info("internal alert suppressed (%dx in %.0fmin): %s",
                    n, window, subject)
        return False
    with _suppress_lock:
        repeats = _suppressed_since_send.pop(key, 0)
    if repeats:
        body = ("[%d identical alert(s) suppressed in the last %.0f min — "
                "this is the %dth]\n\n%s" % (repeats, ALERT_THROTTLE_MIN, repeats + 1, body))
    html = (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='color-scheme' content='light only'>"
        "<meta name='supported-color-schemes' content='light'>"
        "<style>:root{color-scheme:light only;supported-color-schemes:light;}</style></head>"
        "<body bgcolor='#faf8f5' style='margin:0;padding:0;background:#faf8f5;color-scheme:light only;'>"
        "<div style='font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13px;"
        "background:#faf8f5;padding:16px 20px;border-left:3px solid #e6b470;'>"
        f"<pre style='margin:0;white-space:pre-wrap;color:#1a2a1f;'>{_escape(body)}</pre>"
        "</div></body></html>"
    )
    return _send_via_resend(
        to=to or INTERNAL_ALERT_TO,
        subject=f"[{ALERT_SUBJECT_PREFIX}] {subject}",
        html=html,
        text=body,
    )


def _escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
