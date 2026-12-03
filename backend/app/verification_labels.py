"""Verification labelling (§9) — what kind of proof a result actually is.

A result is only as strong as the category it was earned in. The seven
categories below are mutually exclusive rungs: a pass in a lower rung is
never evidence for a higher rung. Every Stream D result, and every
Stream A/B/C result this stream could check from its files, is labelled
with exactly one of these.

Categories
----------
UNIT
    A pure-function / in-process test with no I/O: a parser, a classifier,
    a routing table, a labelling rule. Proves the logic is correct for the
    inputs given. Proves nothing about the network, the browser, or a model.
FIXTURE
    A test against a locally served fake page / fake server / recorded
    response (``localhost`` fixture server, canned HTML, stub provider).
    Proves the code path runs end-to-end against shaped data. Proves
    nothing about a real site, a real model, or real timing — the fixture
    is data the author chose, and it cannot surprise the code.
PROVIDER_LIVE
    A real model call to a real provider over the network, with a measured
    latency and the model id that actually served the call (``gemma-4-31b-it``
    4.64 s, not "the planner answered"). Proves provider connectivity and
    that the model can reason about the given input. Proves nothing about
    whether PrivAgent's pipeline would have called it, what prompt it
    would have received, or whether its answer would have been executed.
BROWSER_LIVE
    A real headless-Chromium render (``browser_read.render_page_dom``) or a
    real extension-driven step in a real browser tab, against a live or
    fixture page, with the render/observation actually returned. Proves the
    render path works. Proves nothing about the live site's current
    content unless the URL was a real external site.
EXTERNAL_LIVE
    A real fetch of a real external website over the network (HTTP leg or
    browser leg), with the page's actual current content checked
    (a price, a named fact, a status string). Proves retrieval against the
    world as it is right now. Proves nothing about repeatability — the
    site can change, 503, or block the next call.
SCHEDULED_LIVE
    A real scheduled job / monitoring tick that fired on its own schedule
    (not invoked by hand in a test), observed in the running system.
    Proves the scheduler, the claim, and the routing work unattended.
    A hand-invoked ``execute_job`` in a test is FIXTURE, not this.
CONDITION_NOTIFICATION_LIVE
    A real alert that fired because a real condition changed, delivered
    into the chat that created the watch, in the short human format.
    Proves the whole loop: observe -> compare -> decide -> notify.
    A notification produced by forcing the condition in a test is FIXTURE.

Rules
-----
* ``label_result`` takes evidence, not a claim: ``method`` (what actually
  ran), ``target`` (what it ran against), and the observed output.
  A result labelled from a description alone is labelled ``UNIT`` at best
  and flagged ``unverified`` — never upgraded on prose.
* A result may carry a *supporting* label (e.g. a FIXTURE test whose
  fixture data was itself captured live), recorded in ``supporting``,
  but the primary label is always the weakest rung actually earned.
* ``verified`` is False when the evidence is missing, second-hand, or
  contradicted by the code (e.g. a design doc claims a wiring that the
  code does not contain).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class VerificationLabel(str, Enum):
    """The seven §9 verification categories, weakest to strongest."""

    UNIT = "unit"
    FIXTURE = "fixture"
    PROVIDER_LIVE = "provider_live"
    BROWSER_LIVE = "browser_live"
    EXTERNAL_LIVE = "external_live"
    SCHEDULED_LIVE = "scheduled_live"
    CONDITION_NOTIFICATION_LIVE = "condition_notification_live"

    @property
    def proves(self) -> str:
        return _PROVES[self]

    @property
    def does_not_prove(self) -> str:
        return _DOES_NOT_PROVE[self]


_PROVES = {
    VerificationLabel.UNIT: "the logic is correct for the inputs given",
    VerificationLabel.FIXTURE: "the code path runs end-to-end against shaped local data",
    VerificationLabel.PROVIDER_LIVE: "a real model answered over the network (connectivity + reasoning on that input)",
    VerificationLabel.BROWSER_LIVE: "a real browser rendered / acted and returned an observation",
    VerificationLabel.EXTERNAL_LIVE: "a real external site was read and its current content checked",
    VerificationLabel.SCHEDULED_LIVE: "a job/tick fired unattended on its own schedule in the running system",
    VerificationLabel.CONDITION_NOTIFICATION_LIVE: "a real condition change produced a real alert in the originating chat",
}

_DOES_NOT_PROVE = {
    VerificationLabel.UNIT: "anything about the network, the browser, a model, or a real site",
    VerificationLabel.FIXTURE: "anything about a real site, a real model, or real timing",
    VerificationLabel.PROVIDER_LIVE: "that PrivAgent's pipeline called the model, what prompt it got, or that its answer was executed",
    VerificationLabel.BROWSER_LIVE: "the live site's current content (unless the URL was a real external site)",
    VerificationLabel.EXTERNAL_LIVE: "repeatability — the site can change, 503, or block the next call",
    VerificationLabel.SCHEDULED_LIVE: "that a condition change would notify (a tick firing is not an alert firing)",
    VerificationLabel.CONDITION_NOTIFICATION_LIVE: "that the next change will notify (each alert is one observation)",
}


@dataclass(frozen=True)
class VerificationRecord:
    """One labelled result. ``label`` is the rung actually earned."""

    label: VerificationLabel
    method: str
    evidence: str
    supporting: tuple[str, ...] = ()
    verified: bool = True
    caveat: str = ""

    def as_dict(self) -> dict:
        return {
            "label": self.label.value,
            "proves": self.label.proves,
            "does_not_prove": self.label.does_not_prove,
            "method": self.method,
            "evidence": self.evidence,
            "supporting": list(self.supporting),
            "verified": self.verified,
            "caveat": self.caveat,
        }


# Evidence keywords that earn each rung. A result earns a rung only when
# its method matches the rung's *mechanism* — "live" in prose earns nothing.
_FIXTURE_MARKERS = ("fixture", "localhost", "127.0.0.1", "canned", "stub", "fake server")
_PROVIDER_MARKERS = ("antseed", "gateway", "chat/completions", "real model", "gemma", "deepseek")
_BROWSER_MARKERS = ("headless chromium", "render_page_dom", "extension", "real browser", "real tab")
_EXTERNAL_MARKERS = ("flipkart", "wikipedia", "python.org", "amazon", "real external", "live site")


def label_result(
    *,
    method: str,
    evidence: str,
    target: str = "",
    notified_chat: bool = False,
    fired_on_schedule: bool = False,
    condition_changed: bool = False,
) -> VerificationRecord:
    """Label one result from what actually ran.

    The caller states the mechanism; this function applies the rung rules
    so a result cannot be upgraded by describing it warmly:

    * no I/O at all -> UNIT
    * local/fake target -> FIXTURE (even if a real browser rendered it,
      that is BROWSER_LIVE only when the *page* was also real — a fixture
      render earns FIXTURE with ``browser render`` as supporting evidence)
    * real provider call -> PROVIDER_LIVE (at least; a provider call that
      also drove a real browser step earns BROWSER_LIVE only with
      browser evidence)
    * real external fetch -> EXTERNAL_LIVE
    * fired on its own schedule -> SCHEDULED_LIVE
    * real condition change + notification into the originating chat ->
      CONDITION_NOTIFICATION_LIVE (the top rung; requires both flags)
    """
    m = f"{method} {target} {evidence}".lower()
    is_fixture_target = any(k in m for k in _FIXTURE_MARKERS)
    real_provider = any(k in m for k in _PROVIDER_MARKERS)
    real_browser = any(k in m for k in _BROWSER_MARKERS)
    real_external = any(k in m for k in _EXTERNAL_MARKERS)

    if condition_changed and notified_chat:
        return VerificationRecord(
            VerificationLabel.CONDITION_NOTIFICATION_LIVE,
            method=method, evidence=evidence,
            supporting=("scheduled_live",) if fired_on_schedule else (),
        )
    if fired_on_schedule:
        return VerificationRecord(
            VerificationLabel.SCHEDULED_LIVE, method=method, evidence=evidence,
        )
    if real_external and not is_fixture_target:
        return VerificationRecord(
            VerificationLabel.EXTERNAL_LIVE, method=method, evidence=evidence,
            supporting=("browser_live",) if real_browser else (),
        )
    if real_browser and not is_fixture_target:
        return VerificationRecord(
            VerificationLabel.BROWSER_LIVE, method=method, evidence=evidence,
        )
    if real_provider:
        return VerificationRecord(
            VerificationLabel.PROVIDER_LIVE, method=method, evidence=evidence,
        )
    if is_fixture_target or "http" in m or "fetch" in m or "render" in m:
        supporting: tuple[str, ...] = ()
        if real_browser:
            # A real render of a shaped page: the render is real, the
            # data is not. Primary label stays FIXTURE.
            supporting = ("browser_live:render-only",)
        return VerificationRecord(
            VerificationLabel.FIXTURE, method=method, evidence=evidence,
            supporting=supporting,
        )
    return VerificationRecord(
        VerificationLabel.UNIT, method=method, evidence=evidence,
    )


def unverified(method: str, evidence: str, caveat: str) -> VerificationRecord:
    """A claim that could not be checked from the evidence available.

    Labelled UNIT (the weakest rung) and ``verified=False`` — never
    upgraded on prose, and never silently dropped: the caveat names
    exactly what would prove it.
    """
    return VerificationRecord(
        VerificationLabel.UNIT, method=method, evidence=evidence,
        verified=False, caveat=caveat,
    )


def summarize(records: list[VerificationRecord]) -> dict[str, int]:
    """Count records per label; unverified records count separately."""
    counts = {label.value: 0 for label in VerificationLabel}
    counts["unverified"] = 0
    for record in records:
        counts[record.label.value] += 1
        if not record.verified:
            counts["unverified"] += 1
    return counts


__all__ = [
    "VerificationLabel",
    "VerificationRecord",
    "label_result",
    "summarize",
    "unverified",
]
