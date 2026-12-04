"""Atomic monitoring baselines, condition checks and deduplicated events."""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from typing import Any

from . import db
from .privacy import _redact_text

# Price extraction is label-aware (Stream 2): the disambiguator in
# extractors.research classifies EVERY currency amount on the page
# — current / MRP-original / discount / taxes / shipping-or-other —
# and the watched price is only ever the current one. The old
# contextual patterns listed "mrp" as a price word, so "MRP ₹9,999"
# printed before the selling price BECAME the watched price; a
# price-filter bound ("Price … Min ₹10,000" in a search sidebar) did
# the same until it was special-cased. Both are subsumed here: the
# disambiguator's exclusion labels run before its current-price
# labels, and a filter bound is classified as "other". Imported
# lazily: extractors.research only needs website_resolver (stdlib),
# but change_detector sits on the monitoring import path and must
# never gain an import-time cycle.
def _extract_price(observation: dict[str, Any], text: str) -> tuple[float | None, str | None]:
    """The watched price for an observation — structured first,
    label-disambiguated second, unambiguous-single-amount last.

    1. Structured metadata (``observation["price"]`` from
       monitor_check: JSON-LD / microdata / meta / JSON product
       API), already validated there.
    2. The amount labelled as the current/selling price
       ("Selling price ₹4,199", "Price: ₹4,199") — an MRP, a
       discount ("Save ₹5,800"), a tax amount, a shipping amount
       or a filter bound is never the current price, however early
       it appears on the page.
    3. The ONLY currency amount in the whole text (unambiguous —
       a one-line browser observation such as "₹100"), and only
       when it carries no exclusion label (a lone "MRP ₹9,999"
       is not a price).
    4. None — several competing amounts and no structure means the
       price is unknown, and guessing the first one (often a banner
       or an MRP) is worse than reporting "Price unavailable".
    """
    structured = observation.get("price")
    if isinstance(structured, (int, float)) and structured > 0:
        return float(structured), (observation.get("price_info") or {}).get("source") if isinstance(observation.get("price_info"), dict) else None
    from .extractors.research import disambiguate_prices

    prices = disambiguate_prices(text)
    current = prices.get("current")
    if current is not None:
        # Source vocabulary is pinned by existing tests: a labelled
        # current price is "contextual", a lone amount
        # "single-amount".
        source = "contextual" if prices.get("current_source") == "labelled" else "single-amount"
        return float(current), source
    return None, None

# Stream C (RC-LIVE-04): ONE URL gate for monitoring, used by creation
# (continuous_monitoring_companion) AND fetch (monitor_check /
# monitoring_scheduler). The fetch gate already allows the 127.0.0.1
# fixture host and keeps the SSRF guard for public hosts; the creation
# gate (website_resolver.is_safe_public_url, used by
# POST /api/control/missions) rejects 127.0.0.1, so a watch the fetch
# path would happily check could never be created. This wrapper is the
# canonical entry point — do not add a second gate.
def validate_monitor_url(url: str) -> tuple[bool, str | None]:
    """Fail-closed URL gate shared by watch creation and watch checks.

    Allows the 127.0.0.1 fixture host for controlled demos; every other
    loopback/private/link-local/reserved address and embedded-credential
    URL is refused, and public hostnames get the DNS-rebinding check
    (skipped when a proxy resolves the host, as in this sandbox).
    """
    from .monitor_check import _validate_monitor_url

    return _validate_monitor_url(url)


# Stream C (R-12): minimum seconds between two alerts from the same
# watch. A page that changes every tick (live scores, rotating banners
# that survive volatile-stripping) used to alert every tick. The
# default applies to new watches; per-watch override lives in
# monitoring_missions.alert_cooldown_seconds. A daily_price digest is
# a report, not an alert, so it is exempt.
DEFAULT_ALERT_COOLDOWN_S = 60

# Task 2 live monitoring: volatile noise that must NOT alert. Each
# match is replaced by a single space before hashing/diffing, so a
# page whose only change is a timestamp, a "5 minutes ago" label or a
# view counter keeps the same state hash. Real content and prices are
# untouched — a price is never part of these patterns, and a content
# change next to a timestamp still changes the hash.
_MONTHS = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
_VOLATILE_RES = [
    # ISO datetimes: 2026-11-17, 2026-11-17T09:28:00Z
    re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?,?(?!\w)"),
    # Month-name dates: "17 November 2026", "November 17, 2026"
    re.compile(rf"\b\d{{1,2}}\s+{_MONTHS}\s+\d{{4}},?(?!\w)", re.I),
    re.compile(rf"\b{_MONTHS}\s+\d{{1,2}},?\s+\d{{4}},?(?!\w)", re.I),
    # Numeric dates: 17/11/2026, 11-17-2026
    re.compile(r"\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4},?(?!\w)"),
    # Relative time: "5 minutes ago", "an hour ago", "just now"
    re.compile(r"\b\d+\s+(?:seconds?|minutes?|hours?|days?|weeks?|months?|years?)\s+ago,?(?!\w)", re.I),
    re.compile(r"\b(?:a|an)\s+(?:second|minute|hour|day|week|month|year)\s+ago,?(?!\w)", re.I),
    re.compile(r"\bjust now,?(?!\w)", re.I),
    re.compile(r"\bmoments? ago,?(?!\w)", re.I),
    # Rapidly-changing counters: "1,234 views", "57 people online"
    re.compile(r"\b[\d,]+\s+(?:views?|visitors?|likes?|comments?|shares?|followers?|subscribers?|downloads?|plays?),?(?!\w)", re.I),
    re.compile(r"\b[\d,]+\s+people\s+(?:online|viewing|reading|here),?(?!\w)", re.I),
    re.compile(r"\b[\d,]+\s+online,?(?!\w)", re.I),
    # "posted today / updated yesterday" flips every day without any
    # real content change; "5 min read" is a layout label, not content.
    re.compile(r"\b(?:posted|updated|published|modified)\s+(?:today|yesterday),?(?!\w)", re.I),
    re.compile(r"\b\d+\s+min\s+read,?(?!\w)", re.I),
    # Ad markers that survive into visible text ("Sponsored", a lone
    # "Advertisement" label) are chrome, not content.
    re.compile(r"\b(?:sponsored|advertisement)\b,?(?!\w)", re.I),
    # Clock times: 09:28, 09:28:14, 9:28 AM
    re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:[AP]M|am|pm)?,?(?!\w)"),
]


def _normalise_volatile(text: str) -> str:
    """Strip volatile timestamps/counters so noise cannot alert."""
    out = text
    for pattern in _VOLATILE_RES:
        out = pattern.sub(" ", out)
    return re.sub(r"\s+", " ", out).strip()


def _state(observation: dict[str, Any]) -> dict[str, Any]:
    text = _redact_text(_normalise_volatile(re.sub(r"\s+", " ", str(observation.get("text") or "")).strip()), 4000)
    names = [_redact_text(_normalise_volatile(str(name)), 120) for name in (observation.get("elements") or [])[:100]]
    # Stream A: the price is NEVER the first currency-looking number
    # in the text (a banner/MRP/related-product price used to become
    # the watched price). Structured metadata wins, then a
    # price-keyword context, then a single unambiguous amount.
    price, price_source = _extract_price(observation, text)
    state: dict[str, Any] = {"text": text, "elements": names, "price": price}
    product_name = observation.get("product_name")
    if not product_name:
        price_info = observation.get("price_info")
        if isinstance(price_info, dict):
            product_name = price_info.get("name")
    if product_name:
        # Identity: the structured product name the price belongs
        # to, so a watch can be checked against the product it
        # names instead of trusting any number on the page.
        state["product_name"] = _redact_text(str(product_name), 200)
    if price_source:
        state["price_source"] = price_source
    return state


def _in_stock_state(state: dict) -> bool:
    """Is this observation's page in stock? A STATE reading.

    Shared by the atomic ``availability`` branch (which adds the
    transition requirement: in stock now AND NOT in stock before)
    and by compound legs (B9 — inside a compound an availability
    leg is a state, not a transition; the compound itself provides
    the change gating, so a compound must also fire when stock
    flipped on an earlier tick and the price drops later).
    """
    blob = " ".join([str(state.get("text") or "")]
                    + [str(e) for e in (state.get("elements") or [])])
    low = blob.lower()
    if re.search(r"\b(?:out of stock|sold out|currently unavailable|"
                 r"notify me when available)\b", low):
        return False
    return bool(re.search(
        r"\b(?:in stock|available to order|add to cart|buy now|"
        r"in-stock)\b", low))


def _triggered(condition: str, params: dict, before: dict, after: dict) -> tuple[bool, str]:
    if condition == "compound":
        # B9: AND/OR of atomic legs, each evaluated independently
        # against the same before/after states. Legs are atomic
        # only — nesting, daily_price (a digest, not a boolean)
        # and unknown leg kinds are rejected loudly, never
        # silently treated as a text change (the default branch
        # below would do exactly that). One exception to the
        # atomic rules: an availability leg is read as a STATE
        # (in stock now?), not a transition — a compound must
        # fire when stock flipped on an earlier tick and the
        # price drops later (or vice versa); the compound-level
        # first-run baselining and last-verdict dedup in
        # evaluate_observation are the change gating, so the
        # state reading cannot alert on a product that was always
        # in stock and always cheap.
        operator = str(params.get("operator") or "").strip().lower()
        legs = params.get("conditions") or []
        if operator not in ("and", "or"):
            raise ValueError("compound condition needs operator 'and' or 'or'")
        if not isinstance(legs, list) or len(legs) < 2 or len(legs) > 5:
            raise ValueError("compound condition needs 2-5 legs")
        _allowed_legs = {"below_price", "price_drop", "availability",
                         "text_change", "new_listings", "release"}
        leg_results: list[tuple[bool, str]] = []
        for leg in legs:
            if not isinstance(leg, dict):
                raise ValueError("compound leg must be a condition object")
            if leg.get("condition_type"):
                from .monitoring_spec import normalize_stored_condition

                leg_params = dict(leg.get("condition_params") or {})
                for key, value in leg.items():
                    if key not in ("condition_type", "kind", "type", "condition_params"):
                        leg_params.setdefault(key, value)
                leg_type, leg_params = normalize_stored_condition(
                    leg["condition_type"], leg_params)
            else:
                # Inline spec-vocabulary leg: resolve it through
                # the one translation layer, like a top-level
                # condition (aliases, params and validation).
                from .monitoring_spec import resolve_spec_condition

                leg_type, leg_params = resolve_spec_condition(leg)
            if leg_type not in _allowed_legs:
                raise ValueError(
                    f"{leg_type!r} cannot be a leg of a compound condition")
            if leg_type == "availability":
                in_stock = _in_stock_state(after)
                leg_results.append(
                    (in_stock, "In stock" if in_stock else "Out of stock"))
            else:
                leg_results.append(_triggered(leg_type, leg_params, before, after))
        mets = [met for met, _ in leg_results]
        met = all(mets) if operator == "and" else any(mets)
        if met:
            fired = [summary for (leg_met, summary) in leg_results if leg_met]
            return True, " + ".join(fired)
        unmet = "; ".join(
            f"{leg.get('condition_type') or leg.get('kind')}: {summary}"
            for leg, (leg_met, summary) in zip(legs, leg_results)
            if not leg_met)
        return False, f"Compound condition not met ({unmet})"
    if condition == "daily_price":
        # Daily price digest (e.g. "every morning at 9am, tell me the
        # price"): reports the current price on EVERY scheduled run,
        # even when it has not changed since yesterday. This is a
        # report, not a change alert — so it never depends on `before`.
        new = after.get("price")
        if new is None:
            return False, "Price unavailable"
        return True, f"Price today: ₹{new:g}"
    if condition == "price_drop":
        old, new = before.get("price"), after.get("price")
        threshold = float(params.get("min_percent", 0))
        if not 0 <= threshold <= 100:
            raise ValueError("price drop threshold must be 0-100%")
        if old is None or new is None or old <= 0:
            return False, "Price unavailable"
        return new < old and (old - new) * 100 / old >= threshold, f"Price changed from {old:g} to {new:g}"
    if condition == "below_price":
        # Absolute threshold ("alert me when the price falls below
        # ₹5000"): fires whenever the observed price is under the
        # threshold — a state, not a change — so the first run can
        # already alert when the product is cheap.
        try:
            threshold = float(params.get("threshold"))
        except (TypeError, ValueError):
            raise ValueError("below-price threshold must be a number") from None
        if threshold <= 0:
            raise ValueError("below-price threshold must be positive")
        new = after.get("price")
        if new is None:
            return False, "Price unavailable"
        return new < threshold, f"Price below ₹{threshold:g} (now ₹{new:g})"
    if condition == "new_listings":
        # New items on a listing / search page (jobs, internships,
        # products): fires when accessible names appear that were not
        # in the previous snapshot. The caller only evaluates this
        # condition when the state changed, so the first run only
        # baselines and never alerts. Reordering alone can surface a
        # name the snapshot window dropped, so the summary names the
        # new items for the human to judge.
        before_names = {item.casefold() for item in before.get("elements") or []}
        if not before_names:
            # The previous snapshot had no items (login wall, empty
            # results, failed load): do NOT treat the first non-empty
            # snapshot as "everything is new" — baseline it instead,
            # or the watch fires once on every existing listing.
            return False, "Baseline: no prior listings to compare"
        new_items = [item for item in (after.get("elements") or []) if item.casefold() not in before_names]
        if not new_items:
            return False, "No new listings"
        shown = ", ".join(new_items[:3])
        extra = f" and {len(new_items) - 3} more" if len(new_items) > 3 else ""
        return True, f"New listings: {shown}{extra}"
    if condition == "availability":
        # Stream A (§1/§6): stock availability — fires when the page
        # goes from not-in-stock to in-stock. "In stock" is a state,
        # but alerting on the first observation would fire for a
        # product that was always in stock, so the first run only
        # baselines (the caller only evaluates this when the state
        # changed, and the baseline has no "before" stock state).
        # Out-of-stock phrasing in the *before* text, or no stock
        # phrasing at all, both count as "was not in stock".
        # (Inside a compound, availability is a STATE — see the
        # compound branch above — only the atomic form requires
        # the transition.)
        was = _in_stock_state(before)
        now_in = _in_stock_state(after)
        if now_in and not was:
            return True, "Back in stock"
        return False, "Out of stock" if not now_in else "In stock (no change)"
    if condition == "release":
        # Stream A (§1): a new release/version — fires when a
        # version-like token (v2.0, 1.4.3, release 3.1) appears in
        # the new observation that was not in the baseline. The
        # first run only baselines (no "before" versions to compare).
        _version_re = re.compile(r"\bv?\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.]+)?\b")
        blob = lambda s: " ".join([str(s.get("text") or "")]
                                 + [str(e) for e in (s.get("elements") or [])])
        before_versions = set(_version_re.findall(blob(before)))
        after_versions = _version_re.findall(blob(after))
        new_versions = [v for v in after_versions if v not in before_versions]
        if not before_versions:
            return False, "Baseline: no prior release to compare"
        if not new_versions:
            return False, "No new release"
        return True, f"New release: {new_versions[0]}"
    if condition == "regex":
        pattern = str(params.get("pattern") or "")
        # A narrow, useful regex subset avoids catastrophic backtracking in
        # the scheduler process. Grouping, backreferences and compound
        # quantifiers are deliberately not accepted.
        if (not pattern or len(pattern) > 120 or any(ch in pattern for ch in "(){}")
                or len(re.findall(r"(?<!\\)[*+?]", pattern)) > 1 or re.search(r"\\[1-9]", pattern)):
            raise ValueError("invalid or unsafe monitor regex")
        found = bool(re.search(pattern, after["text"], re.I))
        previously = bool(re.search(pattern, before["text"], re.I))
        return found and not previously, "Requested text pattern appeared"
    if condition == "element":
        name = str(params.get("name") or "").casefold()
        if not name or len(name) > 120:
            raise ValueError("element condition requires a short accessible name")
        found = any(name in item.casefold() for item in after["elements"])
        previously = any(name in item.casefold() for item in before["elements"])
        return found and not previously, "Requested element appeared"
    return before["text"] != after["text"], "Observed public page content changed"


def evaluate_observation(mission_id: str, observation: dict[str, Any], *,
                         task_id: str | None = None, observed_at: float | None = None,
                         db_path: str | None = None,
                         baseline_only: bool = False) -> dict[str, Any] | None:
    now = time.time() if observed_at is None else observed_at
    # Stream A (§6): an observation with no usable content (empty
    # text, no elements, no structured price) is an extraction
    # failure, not a genuine observation. Persisting it would
    # overwrite a verified baseline with an empty state — and could
    # fake a change (or hide one) on the next tick. Raise instead;
    # the scheduler records the failure and keeps the old baseline.
    # Note: callers that pass a bare {"text": ...} dict (e.g. the
    # control-center legacy helper) are unaffected unless the text
    # is empty AND there are no elements and no price.
    from .monitoring_spec import validate_observation

    _obs_ok, _obs_kind, _obs_reason = validate_observation(observation)
    if not _obs_ok:
        raise ValueError(f"extraction_failure: {_obs_reason}")
    state = _state(observation)
    serialized = json.dumps(state, sort_keys=True)
    digest = hashlib.sha256(serialized.encode()).hexdigest()
    db.init_db(db_path)
    # B2/B9: ensure the spec/lifecycle columns (incl.
    # last_condition_met) exist BEFORE the write transaction
    # below opens — an ALTER from a second connection while this
    # one holds BEGIN IMMEDIATE would hit "database is locked".
    from .monitoring_spec import ensure_monitoring_spec_schema

    ensure_monitoring_spec_schema(db_path)
    with db.get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM monitoring_missions WHERE id=?", (mission_id,)).fetchone()
        if row is None:
            raise ValueError("unknown mission")
        # B10/M4: an email-mission mirror (condition_type ==
        # "email_intelligence") must never be evaluated here. The
        # mirror's state (last_state_hash / next_run_at / alert hash)
        # has no counterpart in email_monitoring_missions, so writing
        # it would diverge the two rows — the exact divergence
        # update_email_mission was built to prevent. Email missions
        # are evaluated by the email tick (monitoring_scheduler routes
        # them to run_email_mission_tick before any observation job);
        # a call that reaches here with one is a routing bug, and
        # refusing loudly is the only honest outcome.
        if (row["condition_type"] or "") == "email_intelligence":
            raise ValueError(
                "email missions are evaluated by the email tick, not the change detector"
            )
        # B2: normalise the stored condition before evaluating —
        # a legacy row (percent_discount / price_below / in_stock
        # stored types, percent / value params) evaluates as its
        # canonical kind even before migrate_legacy_conditions
        # has rewritten it.
        from .monitoring_spec import normalize_stored_condition

        try:
            _raw_params = json.loads(row["condition_params"] or "{}")
        except Exception:
            _raw_params = {}
        if not isinstance(_raw_params, dict):
            _raw_params = {}
        condition_type, condition_params = normalize_stored_condition(
            row["condition_type"], _raw_params)
        before = json.loads(row["last_state_json"] or "{}")
        changed = bool(row["last_state_hash"] and row["last_state_hash"] != digest)
        # A daily-price digest reports on every scheduled run, even when
        # nothing changed (and even on the first run, when there is no
        # baseline yet). A below-price threshold is likewise a state,
        # not a change: being under the threshold is alert-worthy on
        # the first run too (the product may already be cheap) — but
        # unlike the digest it is deduplicated by state digest, so a
        # steady below-threshold price alerts once, not every tick.
        # Every other condition only fires on a change, and is
        # deduplicated by the alert hash.
        compound_verdict: int | None = None
        # The hash recorded as last_alert_hash. For most conditions
        # it is the full state digest; below_price overrides it
        # below (see the D1 note there).
        alert_hash_to_store = digest
        if condition_type == "daily_price":
            should_alert, summary = _triggered(condition_type, condition_params,
                                               before, state)
            fire = should_alert
        elif condition_type == "below_price":
            should_alert, summary = _triggered(condition_type, condition_params,
                                               before, state)
            # D1 (2026-12-03, live Flipkart run): below_price is a
            # STATE — should_alert stays True while the price sits
            # under the threshold — so deduping on the full state
            # digest re-fires whenever the page text wobbles
            # (rotating offers, delivery copy) once the 60 s
            # cooldown lapses, even at an unchanged price. The
            # alert-worthy state is the PRICE under the threshold,
            # not the page text: dedup on (condition, threshold,
            # price). Same price + wobbled text stays silent; a
            # further drop alerts once more; leaving and re-entering
            # the state alerts again.
            alert_digest = hashlib.sha256(json.dumps(
                {"condition": "below_price",
                 "threshold": condition_params.get("threshold"),
                 "price": state.get("price")}, sort_keys=True).encode()).hexdigest()
            fire = should_alert and alert_digest != row["last_alert_hash"]
            alert_hash_to_store = alert_digest
        elif condition_type == "compound":
            # B9: a compound is a change condition — the first run
            # only baselines (changed is False without a stored
            # hash), and it fires once per genuine change. Dedup
            # uses the stored last compound verdict, not the state
            # digest: below -> above -> below again to the same
            # price is a genuine new change and must re-fire, which
            # a digest comparison would swallow.
            if changed:
                should_alert, summary = _triggered(condition_type, condition_params,
                                                   before, state)
                try:
                    prev_met = row["last_condition_met"]
                except (KeyError, IndexError, TypeError):
                    prev_met = None
                fire = bool(should_alert and not prev_met)
                compound_verdict = 1 if should_alert else 0
            else:
                # Phase 2 item 2.6 (P1-12 / S4-06): the baseline
                # tick (or any unchanged tick) evaluates the legs
                # against the state itself — the steady-state
                # verdict — and stores it WITHOUT firing, so the
                # next tick's prev_met check is meaningful. State
                # legs (below_price, availability) read the current
                # state; change legs (text_change, price_drop,
                # new_listings, release) read False against an
                # identical before/after. A compound whose legs were
                # already met at baseline stores 1, so a later
                # wobble-only tick stays silent; a compound not met
                # at baseline stores 0, so a genuine transition
                # into met fires.
                baseline_met, _baseline_summary = _triggered(
                    condition_type, condition_params, state, state)
                should_alert, summary = False, "Unchanged"
                fire = False
                compound_verdict = 1 if baseline_met else 0
        elif changed:
            should_alert, summary = _triggered(condition_type, condition_params,
                                               before, state)
            fire = should_alert and digest != row["last_alert_hash"]
        else:
            should_alert, summary = False, "Unchanged"
            fire = False
        event = None
        # Stream C (R-12): alert cooldown. The dedup above already
        # suppresses repeat alerts for the SAME state; the cooldown
        # suppresses a *different* change arriving while the previous
        # alert is still fresh, so a fast-changing page cannot spam
        # the user every tick. The state is still stored, so nothing
        # is lost — only the alert is held. Daily-price digests are
        # reports, not alerts, and are exempt.
        cooldown = DEFAULT_ALERT_COOLDOWN_S
        try:
            stored_cd = row["alert_cooldown_seconds"]
            if stored_cd is not None:
                cooldown = max(0, int(stored_cd))
        except (KeyError, IndexError, TypeError, ValueError):
            pass
        last_alert = row["last_alert_at"]
        if (fire and condition_type != "daily_price" and last_alert
                and now - float(last_alert) < cooldown):
            fire = False
        # Phase 2 item 2.5 (P1-11 / S4-07, option B): a baseline
        # evaluation stores the state but never fires — no event row
        # and no last_alert_hash, so the first scheduled tick fires
        # an already-satisfied below_price / daily_price exactly
        # once (below_price dedups on alert_digest !=
        # last_alert_hash, which stays NULL until that tick).
        if fire and not baseline_only:
            event = {"id": str(uuid.uuid4()), "mission_id": mission_id, "task_id": task_id,
                     "detected_at": now, "title": row["title"], "summary": summary,
                     "diff_data": {"before": before.get("text", "")[:250], "after": state["text"][:250],
                                   "old_price": before.get("price"), "new_price": state.get("price")}}
            conn.execute("""INSERT INTO monitoring_events
                (id,mission_id,task_id,detected_at,title,summary,diff_data,state_hash)
                VALUES(?,?,?,?,?,?,?,?)""", (event["id"], mission_id, task_id, now, row["title"],
                  summary, json.dumps(event["diff_data"]), digest))
            conn.execute("UPDATE monitoring_missions SET last_alert_hash=?,last_alert_at=? WHERE id=?",
                         (alert_hash_to_store, now, mission_id))
        from .monitoring_scheduler import next_due_at
        next_run = next_due_at(row["trigger_type"], row["schedule_cron"], row["interval_seconds"], now)
        conn.execute("""UPDATE monitoring_missions SET last_state_hash=?,last_state_json=?,last_run_at=?,next_run_at=?
            WHERE id=?""", (digest, serialized, now, next_run, mission_id))
        if compound_verdict is not None:
            # B9: record the compound verdict for the next tick's
            # dedup (fire once per genuine change, re-fire on a
            # genuine re-entry). Best-effort on a DB whose schema
            # migration has not run — the tick must never fail here.
            try:
                conn.execute("UPDATE monitoring_missions SET last_condition_met=? WHERE id=?",
                             (compound_verdict, mission_id))
            except Exception:
                pass
    return event


async def broadcast_event(event: dict[str, Any]) -> None:
    """Deliver one monitoring event to the user — live AND durable.

    Stream C (R-01/R-04): the old version only fanned out to open
    WebSocket clients and marked `notification_sent=1` when any socket
    accepted the JSON — "delivered" meant "a socket took it", not "the
    user saw it", and a closed frontend meant the event vanished. Now:

    1. The envelope keeps the `MISSION_EVENT_TRIGGERED` name and adds
       the contract §3 fields (mission_id, title, message, event_id,
       created_at ISO-8601 UTC) at the top level; the old taskId /
       payload shape is kept for backward compatibility.
    2. The alert is ALSO posted into the watch's conversation
       (db.add_message — the same precedent the email tick uses), so
       it is visible in chat history whenever the user reopens that
       chat, even with no socket ever connected.
    3. The alert is ALSO written to the notification outbox
       (``monitoring_scheduler.post_outbox_notification``, kind
       ``monitor``, ref_id = the event id) — the durable
       notification row the reconnect pull
       (``GET /api/monitoring/events``) returns. The unified pull
       deduplicates it against the monitoring_events row, so one
       alert is never counted or listed twice.
    4. `notification_sent` / `delivered_at` are set ONLY when at least
       one of those channels actually took the event. An event is not
       "delivered" until a client acknowledges it or the missed-event
       pull (GET /api/monitoring/events) returns it — see
       monitoring_scheduler.mark_events_delivered.
    """
    from starlette.websockets import WebSocketDisconnect, WebSocketState
    from .hub import hub
    created_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(event.get("detected_at") or time.time())))
    # Stream A (§5): resolve the watch's chat FIRST so the live WS
    # envelope carries it (the frontend drops a chat-tagged frame in
    # any other chat) and the durable channels below can reuse it.
    # A missing mission row means chat_id stays None and the frame
    # renders everywhere, as before — never a crash.
    chat_id = None
    try:
        mission_id = event.get("mission_id")
        if mission_id:
            with db.get_connection() as conn:
                row = conn.execute(
                    "SELECT conversation_id FROM monitoring_missions WHERE id=?",
                    (mission_id,),
                ).fetchone()
                chat_id = row["conversation_id"] if row else None
    except Exception:
        chat_id = None
    envelope = {
        "type": "MISSION_EVENT_TRIGGERED",
        "mission_id": event.get("mission_id"),
        "chat_id": chat_id,
        "taskId": event.get("task_id"),
        "title": event.get("title") or "Watch alert",
        "message": event.get("summary") or "",
        "event_id": event.get("id"),
        "created_at": created_iso,
        "payload": event,
    }
    delivered = False
    for ws in list(hub.client_sockets):
        if getattr(ws, "client_state", None) == WebSocketState.DISCONNECTED or getattr(ws, "application_state", None) == WebSocketState.DISCONNECTED:
            hub.client_sockets.remove(ws) if ws in hub.client_sockets else None
            continue
        try:
            await ws.send_json(envelope)
            delivered = True
        except (WebSocketDisconnect, ConnectionResetError, BrokenPipeError, OSError):
            hub.client_sockets.remove(ws) if ws in hub.client_sockets else None
        except Exception:
            hub.client_sockets.remove(ws) if ws in hub.client_sockets else None
    # Durable channel: post the alert into the watch's conversation.
    # The frontend loads chat history on open, so this is visible on
    # reopen with no socket involved. Best-effort — a missing chat
    # must never break the live broadcast above. chat_id was resolved
    # before the envelope (Stream A §5).
    try:
        if chat_id:
            db.add_message(
                chat_id,
                "agent",
                f"🔔 Watch alert — {event.get('title') or 'Watch'}: {event.get('summary') or ''}",
                evidence=f"monitoring event {event.get('id')}",
                task_id=event.get("task_id"),
            )
            delivered = True
    except Exception:
        pass
    # Durable notification row: the outbox is the record the
    # reconnect pull returns, independent of any live socket. The
    # unified pull deduplicates this row against the
    # monitoring_events row (same ref_id), so the alert is listed
    # once. Best-effort — a missing outbox table must never break
    # the live broadcast above.
    try:
        from .monitoring_scheduler import post_outbox_notification

        post_outbox_notification(
            "monitor", str(event.get("id") or ""),
            str(event.get("title") or "Watch alert"),
            str(event.get("summary") or ""),
            diff_data={"event_id": event.get("id"),
                       "mission_id": event.get("mission_id")},
            conversation_id=chat_id,
        )
    except Exception:
        pass
    if delivered:
        # delivered_at is added by monitoring_scheduler.ensure_stream_c_schema;
        # a DB that has not run the migration (e.g. a test temp DB) falls
        # back to the pre-existing notification_sent-only update.
        with db.get_connection() as conn:
            try:
                conn.execute(
                    "UPDATE monitoring_events SET notification_sent=1, delivered_at=? WHERE id=?",
                    (time.time(), event["id"]),
                )
            except Exception:
                conn.execute(
                    "UPDATE monitoring_events SET notification_sent=1 WHERE id=?",
                    (event["id"],),
                )
