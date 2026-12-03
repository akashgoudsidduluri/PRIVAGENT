"""W3 ground-truth classification checks (2026-12-03).

LOCAL-COPY-OF-REAL-MAIL fixtures built from the real Gmail ground
truth the user checked in device Chrome 3 Dec ~16:51 IST
(akashgoudsidduluri@gmail.com, Primary 1-50 of 8,161). The mail
BODIES were never opened, so subject/snippet/body here are
RECONSTRUCTED from the ground-truth summary (sender, topic, dates,
facts) — NOT verbatim copies of the real mails, and NOT a live scan.
What is verbatim from ground truth: the CampusCrew subject + snippet
("Last 4 Hours: Action Required for your AWS Goodies!" /
"recently shortlisted for Amazon Stu…"), and the facts each fixture
asserts on (Jolly due 5 Dec 2026, Zoho task; HackerRank AI screen
10-12 min; Diffzene Java intern; Crossing left by the user;
CampusCrew Amazon shortlist).

These tests run under pytest, so classify_email uses its
deterministic fallback (no LLM call). The same fixtures are also run
against the LIVE provider separately (see /tmp/w3_classify_live.py)
and the two verdicts are compared in the W3 report.
"""
from __future__ import annotations

from app.email_intelligence.classifier import classify_email
from app.email_intelligence.models import EmailItem


def _mail(id: str, sender: str, subject: str, snippet: str, body: str) -> EmailItem:
    return EmailItem(
        id=id, sender=sender, subject=subject, snippet=snippet, body_text=body
    )


# --- Ground-truth fixtures (LOCAL-COPY-OF-REAL-MAIL, reconstructed) ---

JOLLY = _mail(
    "gt-jolly",
    "Internshala <internships@internshala.com>",
    "Assignment from Jolly Healthcare",
    "Jolly Healthcare has shared an assignment for the Full Stack Development Internship.",
    "Hi Akash, Jolly Healthcare has shared an assignment for the Full Stack "
    "Development Internship you applied for. Please complete the Zoho task "
    "(Zoho Desk / CRM / Creator) and record a short video explaining your "
    "approach. No prior Zoho experience is expected. Submit your assignment "
    "on Internshala by 5 December 2026. A Google Docs file with the task "
    "details is attached. We have also blocked your calendar on Saturday, "
    "5 December, 6:00 PM - 7:00 PM for the submission walkthrough.",
)

HACKERRANK = _mail(
    "gt-hackerrank",
    "HackerRank <noreply@hackerrank.com>",
    "Your AI Recruiter Screen for SDE Intern, Bangalore",
    "Next step: a 10-12 minute AI Recruiter Screen for the SDE Intern role in Bangalore.",
    "Hi Akash, thanks for applying for the Software Development Engineer "
    "Intern role in Bangalore. The next step is a 10-12 minute AI Recruiter "
    "Screen with Chakra, our AI interviewer (about 15 minutes in total). It "
    "will cover logistics, your graduation year and semester, your college "
    "internship policy and NOC, and other offers. Please complete it soon "
    "using Chrome or Edge on your laptop or desktop with a microphone and "
    "headphones.",
)

DIFFZENE = _mail(
    "gt-diffzene",
    "Internshala <internships@internshala.com>",
    "Java Development Internship at Diffzene",
    "Diffzene is hiring a Java Development intern. High stipend.",
    "Hi Akash, Diffzene is hiring a Java Development intern. This is a "
    "high-stipend internship matching your profile. Apply on Internshala.",
)

CROSSING = _mail(
    "gt-crossing",
    "LinkedIn <notifications@linkedin.com>",
    "Python Developer Intern at Crossing Infotech",
    "Crossing Infotech is hiring a Python Developer Intern.",
    "Crossing Infotech is hiring a Python Developer Intern. "
    "Apply on LinkedIn.",
)

# CampusCrew: subject + snippet verbatim from ground truth; the body
# was NOT opened, so it is empty here — this is exactly the
# snippet-only view the classifier gets when the body is unavailable.
CAMPUSCREW_SNIPPET_ONLY = _mail(
    "gt-campuscrew",
    "CampusCrew <hello@campuscrew.in>",
    "Last 4 Hours: Action Required for your AWS Goodies!",
    "You were recently shortlisted for Amazon Stu…",
    "",
)

NEWSLETTER = _mail(
    "gt-newsletter",
    "Tech Deals Daily <deals@example.com>",
    "This week: 40% off gadgets, new launches, and more",
    "40% off headphones, 25% off keyboards this week.",
    "Hi, check out this week's deals: 40% off headphones, 25% off "
    "keyboards. Unsubscribe any time.",
)

PROMO_WITH_END_DATE = _mail(
    "gt-promo-deadline",
    "Tech Deals Daily <deals@example.com>",
    "Huge sale ends by Friday",
    "50% off everything, ends by Friday",
    "Hi, 50% off everything. Offer ends by Friday. Unsubscribe any time.",
)


def test_ground_truth_jolly_is_important_with_5_dec_deadline():
    """MOST URGENT ground-truth mail: Jolly assignment, deadline
    5 Dec 2026 lives ONLY in the body — the classifier must find it
    from the parsed body, not the snippet."""
    r = classify_email(JOLLY)
    assert r.category == "important", r
    assert r.subcategory == "recruitment", r
    assert r.deadline is not None and "5 December 2026" in r.deadline, r
    assert r.unnecessary_confidence == 0.0


def test_ground_truth_jolly_body_only_deadline():
    """Same mail with the date stripped from the snippet: the deadline
    must still be extracted from the body (Stream C body parsing)."""
    snippet_only = _mail(
        "gt-jolly-snippet",
        JOLLY.sender,
        JOLLY.subject,
        "Jolly Healthcare has shared an assignment.",
        JOLLY.body_text,
    )
    r = classify_email(snippet_only)
    assert r.category == "important", r
    assert r.deadline is not None and "5 December 2026" in r.deadline, r


def test_ground_truth_hackerrank_is_important_no_deadline():
    """HackerRank AI screen 10-12 min, no deadline in the mail."""
    r = classify_email(HACKERRANK)
    assert r.category == "important", r
    assert r.subcategory == "recruitment", r
    assert r.deadline is None, r


def test_ground_truth_diffzene_is_important():
    r = classify_email(DIFFZENE)
    assert r.category == "important", r
    assert r.subcategory == "recruitment", r


def test_ground_truth_crossing_is_important_but_has_no_do_not_apply_flag():
    """Crossing Infotech IS a recruitment mail, so the classifier
    correctly marks it important — but the classifier has NO
    do-not-apply concept. The user LEFT Crossing (generic Google Form,
    no resume upload, 'reply INTERESTED' activation); that decision
    lives only in chat memory, so a tick would alert on Crossing as
    an ordinary opportunity. Documented gap, not a classifier bug:
    the email pipeline has no sender blocklist."""
    r = classify_email(CROSSING)
    assert r.category == "important", r
    assert r.subcategory == "recruitment", r
    assert not hasattr(r, "do_not_apply")
    assert not hasattr(r, "blocked_sender")


def test_ground_truth_campuscrew_snippet_only_is_important():
    """CampusCrew 'shortlisted for Amazon Stu…' on snippet alone:
    'shortlisted' is a recruitment signal and must not need the body
    to be recognised. (Before the fix this came out 'uncertain' —
    no alert would ever fire for a shortlist mail.)"""
    r = classify_email(CAMPUSCREW_SNIPPET_ONLY)
    assert r.category == "important", r
    assert r.subcategory == "recruitment", r


def test_ground_truth_newsletter_is_unnecessary():
    r = classify_email(NEWSLETTER)
    assert r.category == "unnecessary", r
    assert r.subcategory in ("promotional", "newsletter"), r
    assert r.unnecessary_confidence >= 0.80, r


def test_promo_sale_end_date_is_not_a_user_deadline():
    """A sale that 'ends by Friday' must stay unnecessary: the
    auto-detected 'deadline' is a promo end date, not a user
    deadline. (Before the fix the deadline guard flipped this to
    important/promotional and it would have raised a deadline alert
    for an advert.)"""
    r = classify_email(PROMO_WITH_END_DATE)
    assert r.category == "unnecessary", r
    assert r.subcategory == "promotional", r
    assert r.unnecessary_confidence >= 0.80, r
