"""
GMP daily-interval backfill — the multi-year DATA SPONGE for Green Mountain Power.

WHAT IT DOES
For each enabled GMP UtilityAccount, walk BACKWARD in <=90-day windows from today
until GMP says "no data here" (HTTP 404 = the meter's history floor), pulling the
15-minute interval generation CSV for each window. Every raw payload is stored
verbatim in GmpUsageRaw (THE SPONGE — attached to invoices later, re-derivable),
and per-day kWh is derived into GmpDailyGeneration (the queryable layer the Reports
read-contract serves).

WHY WINDOWED + BACKWARD (grounded on a live read-only probe, 2026-06-18):
  • A ~1-year request 503-TIMES-OUT server-side on every account. 60-day windows
    return reliably (≈5,760 rows). So we page at WINDOW_DAYS (default 60).
  • Daily history depth is PER-METER and is NOT the bills endpoint's 16 years.
    Below a meter's earliest data GMP returns a clean 404. Walking backward until
    the 404 lets each meter self-report its true floor — no assumed start year.

SAFETY / CORRECTNESS
  • Idempotent: GmpUsageRaw upserts by (account_id, window_start, window_end);
    GmpDailyGeneration upserts by (account_id, day). Re-running re-pulls only the
    recent (still-changing) windows and any gaps; settled past windows are skipped
    when already stored unless force_refetch=True.
  • Token refresh: a 401/403 triggers one gmp_refresh.refresh_gmp_token retry; the
    refreshed token is persisted back to the session row so the next account reuses it.
  • Per-account isolation: one account's failure never aborts the run.
  • NO daylight gate: this is settled historical data, not live power. (The
    daylight gate applies only to the live poller, not backfill.)
  • NEVER fabricates: a window that 404s or errors writes NOTHING for that range;
    derived kWh is only ever the summed real interval Quantity from a real payload.

ENTRY POINTS
  backfill_account(db, account_id, ...) -> dict     # one account, full history
  backfill_tenant(tenant_id, ...) -> dict           # every enabled GMP account
  rederive_account(db, account_id) -> dict          # re-derive daily from stored raw, NO re-pull
"""
from __future__ import annotations

import logging
import time
from datetime import date, timedelta
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import SessionLocal
from ..models import (
    UtilityAccount, UtilitySession, GmpUsageRaw, GmpDailyGeneration, now,
)
from ..adapters import gmp as gmp_adapter
from ..adapters.gmp import GmpUsageNotFound, GmpUsageTimeout
from .. import sessions as _sessions
from .. import gmp_refresh

log = logging.getLogger("solar_operator.jobs.gmp_daily_backfill")

WINDOW_DAYS = 60          # <=90 (GMP 503s above ~90); 60 gives headroom
MAX_WINDOWS = 400         # hard stop (~65 years of 60d windows) — safety, never hit
EMPTY_STREAK_STOP = 2     # consecutive 404/empty windows that mean "below floor"
MIN_FLOOR_DATE = date(2000, 1, 1)  # absolute sanity floor; never page below this
# A non-200/non-404 window used to stop the walk immediately and mark the
# account "ok" anyway -- a transient GMP hiccup silently under-filled history
# forever. Retry with backoff before giving up (Ford, 2026-07-08: "find every
# instance of us intentionally sabotaging our own reliability").
WINDOW_ERROR_RETRIES = 3
WINDOW_ERROR_BACKOFF_SECONDS = (2, 5, 15)


def _usable_session(db: Session, account: UtilityAccount) -> Optional[UtilitySession]:
    """The session row whose login can read this account (per-customer, else latest)."""
    return _sessions.session_for_account(db, account)


def plan_windows(
    today: date,
    window_days: int = WINDOW_DAYS,
    max_windows: int = MAX_WINDOWS,
    floor_date: date = MIN_FLOOR_DATE,
) -> list[tuple[date, date, date]]:
    """The newest-first walk of (window_start, window_end, fetch_end) cells.

    Pure date arithmetic, no I/O -- so the rule that keeps the sponge finite is
    testable on its own (see tests/test_gmp_backfill_window_grid.py).

    The grid is anchored at ``floor_date``, NOT at today. That is the whole
    point: the sponge de-duplicates on the exact (account, window_start,
    window_end) key, so if the boundaries slide forward a day whenever the job
    runs, every window looks brand-new, nothing is ever skipped, and each run
    re-absorbs the account's entire history. That is what grew gmp_usage_raw to
    21 GB, filled the volume and took the database down on 2026-09-10.

    ``fetch_end`` is the window clamped to "not later than tomorrow" so GMP is
    never asked for a future range, while the row is still STORED under the
    stable grid key.
    """
    today_end = today + timedelta(days=1)  # inclusive of today
    cells = ((today_end - floor_date).days // window_days) + 1
    end = floor_date + timedelta(days=cells * window_days)
    out: list[tuple[date, date, date]] = []
    for _ in range(max_windows):
        start = end - timedelta(days=window_days)
        if start < floor_date:
            break
        if start < today_end:  # skip cells wholly in the future
            out.append((start, end, min(end, today_end)))
        end = start
    return out


def _locked_raw_window(db: Session, account: UtilityAccount, ws: date, we: date):
    """Create-or-lock the window before preserving or replacing source bytes.

    SELECT FOR UPDATE cannot lock a missing row. The unique-key insert serializes
    simultaneous first captures as well, so each response can be versioned.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    dialect = db.get_bind().dialect.name
    factory = {"postgresql": pg_insert, "sqlite": sqlite_insert}.get(dialect)
    if factory is None:
        raise ValueError("raw windows require PostgreSQL or SQLite")
    db.execute(factory(GmpUsageRaw).values(
        tenant_id=account.tenant_id, account_id=account.id,
        account_number=account.account_number, window_start=ws, window_end=we,
    ).on_conflict_do_nothing(index_elements=["account_id", "window_start", "window_end"]))
    return db.execute(select(GmpUsageRaw).where(
        GmpUsageRaw.tenant_id == account.tenant_id,
        GmpUsageRaw.account_id == account.id,
        GmpUsageRaw.window_start == ws,
        GmpUsageRaw.window_end == we,
    ).with_for_update().execution_options(populate_existing=True)).scalar_one()


def _persist_window(
    db: Session,
    account: UtilityAccount,
    ws: date,
    we: date,
    csv_text: str | None,
    parsed: dict,
    http_status: int = 200,
    *, captured_at=None,
) -> tuple[int, int]:
    """Upsert ONE window's raw payload (sponge) + derived per-day rows.
    Returns (daily_inserted, daily_updated)."""
    from ..source_artifacts import put_artifact, preserve_raw_version

    # No response bytes are not a replacement source. Keep prior source and
    # modeled readings readable; callers may retry the missing response.
    if csv_text is None:
        return 0, 0

    # ── 1. raw sponge (verbatim) — idempotent on (account, window) ──
    raw = _locked_raw_window(db, account, ws, we)
    if raw.raw_csv is not None:
        preserve_raw_version(db, raw)
    next_artifact = (put_artifact(db, account.tenant_id, csv_text.encode("utf-8"), "text/csv")
                     if csv_text is not None else None)
    changed = next_artifact != raw.artifact_id
    if changed:
        preserve_raw_version(db, raw)
    raw.fmt = "csv"
    raw.http_status = http_status
    raw.artifact_id = next_artifact
    raw.raw_csv = None
    raw.row_count = parsed["row_count"]
    raw.interval_min = parsed["interval_min"]
    raw.interval_max = parsed["interval_max"]
    raw.fetched_at = captured_at if captured_at is not None else now()
    if changed:
        preserve_raw_version(db, raw)

    # ── 2. derived per-day rows — idempotent on (account, day) ──
    inserted = updated = 0
    by_day = parsed["by_day"]
    if by_day:
        days = list(by_day.keys())
        existing = {
            r.day: r for r in db.execute(
                select(GmpDailyGeneration).where(
                    GmpDailyGeneration.account_id == account.id,
                    GmpDailyGeneration.day.in_(days),
                )
            ).scalars().all()
        }
        for d, agg in by_day.items():
            kwh = agg["kwh"]
            # Settled solar generation should be >= 0; a tiny negative is meter
            # noise. Clamp negatives to 0 in the modeled layer (raw keeps truth).
            if kwh < 0:
                kwh = 0.0
            row = existing.get(d)
            if row is None:
                db.add(GmpDailyGeneration(
                    tenant_id=account.tenant_id, account_id=account.id,
                    account_number=account.account_number, array_id=account.array_id,
                    day=d, kwh=kwh, interval_count=agg["intervals"], source="gmp_api",
                ))
                inserted += 1
            else:
                row.kwh = kwh
                row.interval_count = agg["intervals"]
                row.array_id = account.array_id
                row.source = "gmp_api"
                row.derived_at = now()
                updated += 1
    return inserted, updated


def _refresh_token(db: Session, sess: UtilitySession) -> Optional[str]:
    """Refresh + persist a session's JWT. Returns the new token or None."""
    if not sess.refresh_token:
        return None
    try:
        new_jwt, exp = gmp_refresh.refresh_gmp_token(sess.refresh_token)
    except gmp_refresh.GmpRefreshError as exc:
        log.warning("gmp backfill: token refresh failed for session %s: %s", sess.id, exc)
        sess.refresh_failures = (sess.refresh_failures or 0) + 1
        return None
    sess.api_token = new_jwt
    sess.expires_at = exp
    sess.last_refresh_at = now()
    sess.refresh_failures = 0
    db.flush()
    return new_jwt


def backfill_account(
    db: Optional[Session],
    account_id: int,
    *,
    window_days: int = WINDOW_DAYS,
    force_refetch: bool = False,
    max_windows: int = MAX_WINDOWS,
) -> dict[str, Any]:
    """Backfill the FULL available daily history for one GMP account.

    force_refetch=False (default): skip windows already stored in the sponge
    (idempotent incremental); always re-pulls the most-recent window (still
    changing). True: re-pull every window (e.g. after a parser fix — though
    rederive_account is cheaper for that).

    Returns an evidence summary: windows fetched, rows, the REAL date range GMP
    returned, and the discovered history floor.
    """
    _own = db is None
    if _own:
        db = SessionLocal()
    summary: dict[str, Any] = {
        "account_id": account_id, "status": "ok",
        "windows_fetched": 0, "windows_skipped": 0, "windows_404": 0,
        "raw_rows_total": 0, "daily_inserted": 0, "daily_updated": 0,
        "earliest_day": None, "latest_day": None, "history_floor": None,
        "errors": [],
    }
    try:
        account = db.get(UtilityAccount, account_id)
        if account is None or account.provider != "gmp":
            summary["status"] = "skipped"
            summary["errors"].append("not a GMP account")
            return summary
        if not account.account_number:
            summary["status"] = "skipped"
            summary["errors"].append("no account_number")
            return summary

        sess = _usable_session(db, account)
        if sess is None or not sess.api_token:
            summary["status"] = "skipped"
            summary["errors"].append("no usable session token — owner must reconnect GMP")
            return summary
        jwt = sess.api_token

        # pre-emptive refresh if expired/near-expiry
        if sess.expires_at and sess.expires_at <= now():
            new = _refresh_token(db, sess)
            if new:
                jwt = new

        # Which windows are already stored AND SETTLED, keyed by (ws, we).
        # "Settled" = fetched AFTER the window closed, so GMP can no longer add
        # intervals to it. A window captured while it was still the live window
        # was necessarily incomplete, so we re-pull it until it closes; the
        # sponge's unique (account, window) upsert overwrites it in place, so
        # re-pulling costs nothing in rows.
        stored: dict[tuple, int] = {}
        if not force_refetch:
            for r in db.execute(
                select(GmpUsageRaw.window_start, GmpUsageRaw.window_end,
                       GmpUsageRaw.http_status, GmpUsageRaw.fetched_at).where(
                    GmpUsageRaw.account_id == account.id)
            ).all():
                ws_, we_, status_, fetched_ = r[0], r[1], r[2], r[3]
                # keep 404 windows in the skip set too (don't re-probe the floor)
                if status_ == 404:
                    stored[(ws_, we_)] = status_
                elif fetched_ is not None and fetched_.date() > we_:
                    stored[(ws_, we_)] = status_

        # Anchor the walk to a FIXED grid based at MIN_FLOOR_DATE -- NOT to
        # today. The skip key is the exact (window_start, window_end) pair, so a
        # grid that slides with today's date gives every window a brand-new key
        # on every run: nothing ever matches `stored`, and the job re-absorbs
        # each account's ENTIRE history (~160 windows back to 2000) twice a day.
        # That is what grew gmp_usage_raw to 21 GB, filled the 30 GB volume and
        # took Postgres down on 2026-09-10. A fixed grid makes the key stable,
        # so each settled window is fetched exactly once, forever.
        empty_streak = 0
        earliest = latest = None
        floor: Optional[date] = None

        for index, (start, end, fetch_end) in enumerate(plan_windows(
            date.today(), window_days, max_windows
        )):
            key = (start, end)
            # Always re-pull the newest window (idx 0, still-changing data);
            # skip already-stored older windows unless force_refetch.
            is_newest = index == 0
            if not force_refetch and key in stored and not is_newest:
                summary["windows_skipped"] += 1
                empty_streak = empty_streak + 1 if stored[key] == 404 else 0
                if empty_streak >= EMPTY_STREAK_STOP:
                    break
                continue

            csv_text, parsed, status_code, retried = _fetch_one_window(
                db, sess, account, jwt, start, fetch_end
            )
            if retried and sess.api_token != jwt:
                jwt = sess.api_token  # refreshed mid-loop

            if status_code == 404:
                # Below this meter's floor. Record a 404 sponge marker so we
                # don't re-probe, and count toward the empty streak.
                _record_404(db, account, start, end)
                summary["windows_404"] += 1
                empty_streak += 1
                if empty_streak >= EMPTY_STREAK_STOP:
                    floor = floor or (latest and start)
                    break
                continue
            if status_code != 200:
                # Retry with backoff before giving up on this window -- a single
                # GMP hiccup used to permanently stop the walk here AND still
                # report the account "ok", silently under-filling history with
                # no way to tell (Ford, 2026-07-08: "find every instance of us
                # intentionally sabotaging our own reliability").
                for attempt, backoff in enumerate(WINDOW_ERROR_BACKOFF_SECONDS, start=1):
                    if status_code == 429:
                        break
                    time.sleep(backoff)
                    csv_text, parsed, status_code, retried = _fetch_one_window(
                        db, sess, account, jwt, start, fetch_end
                    )
                    if retried and sess.api_token != jwt:
                        jwt = sess.api_token
                    if status_code == 200:
                        break
                    log.warning("gmp backfill: account %s window %s..%s retry %d/%d got HTTP %s",
                               account_id, start, end, attempt, WINDOW_ERROR_RETRIES, status_code)
                if status_code == 429:
                    summary["rate_limited"] = True
                    summary["status"] = "partial"
                    summary["errors"].append(f"{start}..{end}: HTTP 429; sweep deferred")
                    break
                if status_code != 200:
                    summary["errors"].append(f"{start}..{end}: HTTP {status_code} (gave up after "
                                             f"{WINDOW_ERROR_RETRIES} retries)")
                    # Genuinely stuck -- stop walking deeper, but be HONEST that this
                    # account's history is incomplete rather than silently "ok".
                    summary["status"] = "partial"
                    break

            empty_streak = 0
            ins, upd = _persist_window(db, account, start, end, csv_text, parsed, 200)
            summary["windows_fetched"] += 1
            summary["raw_rows_total"] += parsed["row_count"]
            summary["daily_inserted"] += ins
            summary["daily_updated"] += upd
            if parsed["interval_min"]:
                earliest = parsed["interval_min"] if earliest is None else min(earliest, parsed["interval_min"])
            if parsed["interval_max"]:
                latest = parsed["interval_max"] if latest is None else max(latest, parsed["interval_max"])
            # commit per window so a later failure can't lose absorbed data
            db.commit()

        floor = floor or earliest
        summary["earliest_day"] = earliest.isoformat() if earliest else None
        summary["latest_day"] = latest.isoformat() if latest else None
        summary["history_floor"] = floor.isoformat() if floor else None
        db.commit()
        return summary
    except Exception as exc:  # never let one account abort a fleet run
        summary["status"] = "error"
        summary["errors"].append(str(exc))
        log.warning("gmp backfill: account %s failed: %s", account_id, exc, exc_info=True)
        try:
            db.rollback()
        except Exception:
            pass
        return summary
    finally:
        if _own:
            db.close()


def _fetch_one_window(db, sess, account, jwt, start, end):
    """Fetch + parse one window, with a single token-refresh retry on auth
    failure and a window-shrink retry on a 503 timeout.
    Returns (csv_text, parsed_dict, status_code, token_was_refreshed)."""
    retried = False
    try:
        csv_text = gmp_adapter.fetch_usage_csv(account.account_number, jwt, start, end)
    except GmpUsageNotFound:
        return "", {"by_day": {}, "row_count": 0, "interval_min": None,
                    "interval_max": None, "service_agreements": [], "unit": None}, 404, retried
    except GmpUsageTimeout:
        # window too big for the server right now — shrink to half and try once
        mid = start + timedelta(days=max(1, (end - start).days // 2))
        try:
            csv_text = gmp_adapter.fetch_usage_csv(account.account_number, jwt, mid, end)
            parsed = gmp_adapter.parse_usage_csv_to_daily(csv_text)
            return csv_text, parsed, 200, retried
        except Exception as exc:
            return "", _empty_parsed(), 429 if _status_of(exc) == 429 else 503, retried
    except ValueError as exc:
        msg = str(exc)
        if ("401" in msg or "403" in msg) and sess.refresh_token:
            new = _refresh_token(db, sess)
            if new:
                retried = True
                try:
                    csv_text = gmp_adapter.fetch_usage_csv(account.account_number, new, start, end)
                except GmpUsageNotFound:
                    return "", _empty_parsed(), 404, retried
                except Exception as exc2:
                    return "", _empty_parsed(), _status_of(exc2), retried
                parsed = gmp_adapter.parse_usage_csv_to_daily(csv_text)
                return csv_text, parsed, 200, retried
        return "", _empty_parsed(), _status_of(exc), retried
    except Exception as exc:
        return "", _empty_parsed(), _status_of(exc), retried
    parsed = gmp_adapter.parse_usage_csv_to_daily(csv_text)
    return csv_text, parsed, 200, retried


def _empty_parsed() -> dict:
    return {"by_day": {}, "row_count": 0, "interval_min": None,
            "interval_max": None, "service_agreements": [], "unit": None}


def _status_of(exc: Exception) -> int:
    s = str(exc)
    for code in ("429", "404", "401", "403", "500", "502", "503"):
        if code in s:
            return int(code)
    return 599  # unknown


def _record_404(db: Session, account: UtilityAccount, ws: date, we: date) -> None:
    """Store a 404 marker so the backfill won't re-probe below the floor."""
    raw = _locked_raw_window(db, account, ws, we)
    # A transient missing response must never erase captured successful evidence.
    if raw is not None and (raw.raw_csv is not None or raw.artifact_id is not None):
        return
    raw.fmt = "csv"
    raw.http_status = 404
    raw.raw_csv = None
    raw.row_count = 0
    raw.fetched_at = now()
    db.commit()


def backfill_tenant(
    tenant_id: str, *, window_days: int = WINDOW_DAYS, force_refetch: bool = False,
) -> dict[str, Any]:
    """Backfill every enabled GMP account for a tenant. Per-account isolation."""
    with SessionLocal() as db:
        accts = db.execute(
            select(UtilityAccount.id).where(
                UtilityAccount.tenant_id == tenant_id,
                UtilityAccount.provider == "gmp",
                UtilityAccount.enabled == True,  # noqa: E712
                UtilityAccount.deleted_at.is_(None),
            )
        ).scalars().all()
    results = []
    totals = {"daily_inserted": 0, "daily_updated": 0, "raw_rows_total": 0,
              "accounts_ok": 0, "accounts_partial": 0, "accounts_error": 0,
              "accounts_skipped": 0}
    for aid in accts:
        r = backfill_account(None, aid, window_days=window_days, force_refetch=force_refetch)
        results.append(r)
        totals["daily_inserted"] += r["daily_inserted"]
        totals["daily_updated"] += r["daily_updated"]
        totals["raw_rows_total"] += r["raw_rows_total"]
        if r["status"] == "ok":
            totals["accounts_ok"] += 1
        elif r["status"] == "partial":
            # Retried with backoff and still hit a wall -- got SOME real data,
            # unlike "skipped" (never even tried). Distinct bucket so a
            # persistently-incomplete account is visible, not folded into "ok".
            totals["accounts_partial"] += 1
        elif r["status"] == "error":
            totals["accounts_error"] += 1
        else:
            totals["accounts_skipped"] += 1
        if r.get("rate_limited"):
            break
    return {"tenant_id": tenant_id, "accounts": len(accts), "totals": totals,
            "rate_limited": any(r.get("rate_limited") for r in results),
            "per_account": results}


def rederive_account(db: Optional[Session], account_id: int) -> dict[str, Any]:
    """Re-derive GmpDailyGeneration from already-stored GmpUsageRaw — NO re-pull.
    Use after a parser change to retroactively enrich stored history instantly."""
    from ..source_artifacts import raw_payload_predicate, read_raw_csv
    _own = db is None
    if _own:
        db = SessionLocal()
    try:
        account = db.get(UtilityAccount, account_id)
        if account is None:
            return {"account_id": account_id, "status": "skipped", "reason": "no account"}
        raws = db.execute(
            select(GmpUsageRaw).where(
                GmpUsageRaw.account_id == account_id,
                raw_payload_predicate(GmpUsageRaw),
            )
            .execution_options(yield_per=1)
        ).scalars()
        ins = upd = count = 0
        for raw in raws:
            count += 1
            csv_text = read_raw_csv(db, raw) or ""
            parsed = gmp_adapter.parse_usage_csv_to_daily(csv_text)
            i, u = _persist_window(db, account, raw.window_start, raw.window_end,
                                   csv_text, parsed, raw.http_status, captured_at=raw.fetched_at)
            ins += i
            upd += u
        db.commit()
        return {"account_id": account_id, "status": "ok",
                "windows_rederived": count, "daily_inserted": ins, "daily_updated": upd}
    finally:
        if _own:
            db.close()
