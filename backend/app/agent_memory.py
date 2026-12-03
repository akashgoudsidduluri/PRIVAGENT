"""Real agent memory — semantic, episodic, procedural (Stream F).

This is the memory the planner/research/browser loop consults BEFORE
it spends a planner call. It is deliberately different from the three
things that already exist and are NOT this:

* ``site_hints.json`` — prose hints per domain (static, hand-written).
* ``known_domains.json`` — a static registry/dictionary of valid sites.
* ``long_memory.py`` (Task 9) — operator-written facts/skills/files
  with deterministic keyword recall; never learned from the agent's
  own runs, never consulted before the planner.

What this module adds, in three layers. Every entry carries
``source``, ``confidence`` and a timestamp, and every lookup applies
a freshness rule before it may answer:

* **Semantic** — what the agent *knows*: site name -> domain /
  location / what it is, topic -> explanation + key facts + a
  diagram spec. Learned from prior research/tasks AND from planner
  model knowledge. Lookup is normalised token + alias matching, not
  an exact dictionary key, so "leet code", "LeetCode" and
  "leetcode.com" all match the same entry.
* **Episodic** — what the agent itself *did*: sites visited, prices
  seen, tasks completed, outcomes, with timestamps. A repeat
  "check price of X" is answered from the last verified observation
  ONLY while it is fresh.
* **Procedural** — *how* to do a task on a site, learned from
  successful runs only, stored as steps. The planner gets the steps
  as a head start; it never re-plans from scratch, and replay never
  executes a step blindly (see :func:`recall_procedure`).

Freshness (the critical rule — a stale price is never served as
current):

* live prices: TTL 1 hour. Older -> the fast path returns a
  ``price_stale`` result ("last seen ₹X at <time> — that price is
  stale (>1h old) so it is NOT current") and the caller MUST trigger
  a live check. The note itself never promises a re-check: the
  "Re-checking live…" line is printed only by the branch that
  actually starts the live check (Stream 4, Phase 2 M1).
* stable facts (site -> domain, topic explanations): TTL 30 days.
* other episodic observations: TTL 24 hours.
* procedures: TTL 7 days, and only from verified successful runs.

Sources and confidence. ``model_knowledge`` entries are capped at
0.6 (medium) and are ALWAYS labelled as such — they are planner
model knowledge, never verified live facts, and must never be
presented as verified. ``verified_live_observation`` is 0.9,
``user_taught`` is 0.95. An unknown topic returns ``None`` ("I don't
know") — a stale or low-confidence entry never produces a confident
answer.

Guardrails (enforced here, not by convention):

* a memory hit NEVER bypasses the confirmation / takeover gate for
  a sensitive action. :func:`recall_fast_path` returns ``None`` for
  any instruction that is a sensitive action (buy / pay / apply /
  send / delete / checkout …); :func:`recall_procedure` returns
  steps with ``requires_confirmation=True`` and
  ``auto_execute=False`` — always.
* planner payloads built from memory still go through redaction in
  the caller (this module stores no credentials or PII; see
  :func:`_reject_secret_like`).
* a memory hit NEVER serves a live price as current after its
  1-hour window (see :func:`_price_freshness`).

Storage: one JSON file, ``backend/data/agent_memory.json``
(local-only, untracked — never committed). Writes are atomic
(write to temp + rename). The module is stdlib-only at import time;
the research renderers / models are imported lazily inside
:func:`build_knowledge_package` / :func:`render_topic_artifact` so
unit tests of recall/freshness need no heavy imports.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Optional

__all__ = [
    "PRICE_TTL_S",
    "STABLE_TTL_S",
    "EPISODIC_TTL_S",
    "PROCEDURE_TTL_S",
    "SOURCES",
    "MODEL_KNOWLEDGE_CONFIDENCE",
    "MODEL_KNOWLEDGE_LABEL",
    "AgentMemory",
    "build_knowledge_package",
    "default_store_path",
    "is_sensitive_action",
    "learn_from_observation",
    "learn_procedure",
    "recall_fast_path",
    "recall_procedure",
    "recall_semantic",
    "render_topic_artifact",
    "seed_store",
]

# ---------------------------------------------------------------------------
# Freshness windows (seconds)
# ---------------------------------------------------------------------------
PRICE_TTL_S = 3600            # 1 hour — live prices expire fast
STABLE_TTL_S = 30 * 24 * 3600  # 30 days — site -> domain, topic facts
EPISODIC_TTL_S = 24 * 3600     # 24 hours — other observations / outcomes
PROCEDURE_TTL_S = 7 * 24 * 3600  # 7 days — learned procedures

SOURCES = frozenset({"model_knowledge", "verified_live_observation", "user_taught"})
# Planner model knowledge is medium confidence by construction: it was
# never verified live. Nothing seeded from model knowledge may ever
# be presented as a verified live fact.
MODEL_KNOWLEDGE_CONFIDENCE = 0.6
VERIFIED_CONFIDENCE = 0.9
USER_TAUGHT_CONFIDENCE = 0.95
# Fast path serves a semantic hit at >= 0.5 (seeded model knowledge at
# 0.6 qualifies, labelled); below that it falls back to research.
FAST_PATH_MIN_CONFIDENCE = 0.5

_STORE_VERSION = 1


def default_store_path() -> Path:
    return Path(__file__).resolve().parents[1] / "data" / "agent_memory.json"


# Stream 4 (Phase 2 M7): the label printed IN the chat text for any
# answer served from planner model knowledge. The ``source`` /
# ``confidence`` fields already exist on every fast-path result, but
# they are not shown to the user — this string is, so a seeded
# model_knowledge entry (confidence 0.6, last_verified_at null) is
# never presented as a verified fact.
MODEL_KNOWLEDGE_LABEL = "(From built-in knowledge, unverified — not a live check.)"


def _label_model_knowledge(answer: str, source: Optional[str]) -> str:
    """Append the unverified label to a chat answer served from
    model knowledge; leave verified / user-taught answers untouched."""
    if source == "model_knowledge" and MODEL_KNOWLEDGE_LABEL not in (answer or ""):
        return f"{answer}\n\n{MODEL_KNOWLEDGE_LABEL}" if answer else MODEL_KNOWLEDGE_LABEL
    return answer


# ---------------------------------------------------------------------------
# Sensitive-action guard
# ---------------------------------------------------------------------------
# A memory hit must never auto-execute one of these. The fast path
# returns None for them, so the instruction always goes through the
# normal planner + confirmation / takeover gate.
_SENSITIVE_RE = re.compile(
    r"\b(buy|purchase|pay|checkout|check\s*out|place\s+(an?\s+)?order|"
    r"apply(\s+for|\s+to)?|submit(\s+(an?\s+)?application|\s+the)?|"
    r"send(\s+(an?\s+)?(email|mail|message))?|delete|remove\s+(my\s+)?account|"
    r"cancel(\s+(my\s+)?(order|subscription|booking))?|transfer|withdraw|"
    r"book(\s+(a\s+)?(flight|hotel|ticket|appointment))?|"
    r"sign\s*up|register|subscribe|unsubscribe)\b",
    re.IGNORECASE,
)
# "check price" / "what is the price" is a READ, not an action — the
# sensitive regex must not swallow it. It is excluded by requiring a
# following object for the bare verbs above, and by the explicit
# carve-out in is_sensitive_action.
_PRICE_READ_RE = re.compile(
    r"\b(check|what(?:'s| is)|show|tell\s+me|get|find|track|watch|monitor)"
    r"\b.{0,40}\b(price|cost|rate)\b",
    re.IGNORECASE,
)


def is_sensitive_action(instruction: str) -> bool:
    """True when the instruction asks the agent to DO a consequential
    thing (buy/pay/apply/send/delete/…). A price *check* is a read and
    is not sensitive; "buy the phone at the price you found" is."""
    text = (instruction or "").strip()
    if not text:
        return False
    if _PRICE_READ_RE.search(text) and not re.search(
        r"\b(buy|purchase|pay|checkout|place\s+(an?\s+)?order|apply|submit)\b",
        text, re.IGNORECASE,
    ):
        return False
    return bool(_SENSITIVE_RE.search(text))


# ---------------------------------------------------------------------------
# Normalisation / matching (semantic, not exact-key)
# ---------------------------------------------------------------------------
# NOTE (Stream F review): "check" / "price" / "cost" are deliberately
# NOT stopwords. They were, in the first draft — and that gutted
# procedure aliases ("check price on flipkart" reduced to {flipkart}),
# so a bare "Flipkart" matched a procedure instead of the site entry.
# They are content words for procedures and price reads; dropping them
# would make every price/procedure alias collapse to its site name.
_STOPWORDS = frozenset(
    "a an the and or of to in on for with me my i is are was were be been "
    "please do does did can could will would should it its this that these "
    "those from at by as not no yes if then than so such very just what "
    "how why when where which who explain tell show get find open go visit".split()
)


def _tokens(text: str) -> set[str]:
    return {
        t for t in re.findall(r"[a-z0-9]+", (text or "").lower())
        if len(t) >= 2
    }


def _key_tokens(text: str) -> set[str]:
    """Content tokens (stopwords dropped) — what an entry is *about*."""
    return {t for t in _tokens(text) if t not in _STOPWORDS}


def _match_score(query_tokens: set[str], entry_tokens: set[str]) -> float:
    """Fraction of the entry's key tokens present in the query.

    An entry matches when ALL of its key tokens appear in the query
    (score 1.0, e.g. "leet code" matches key {leetcode} via the alias
    tokens), or when a strong majority does. A single shared token
    against a multi-token key is not a match — that is how "operating
    system" does not fire on a query that merely says "system".
    """
    if not entry_tokens:
        return 0.0
    shared = query_tokens & entry_tokens
    if not shared:
        return 0.0
    return len(shared) / len(entry_tokens)


def _entry_tokens(entry: dict[str, Any]) -> set[str]:
    toks: set[str] = set()
    for field in ("key", "title"):
        toks |= _key_tokens(str(entry.get(field) or ""))
    for alias in entry.get("aliases") or []:
        toks |= _key_tokens(str(alias))
    return toks


# ---------------------------------------------------------------------------
# Entry construction / validation
# ---------------------------------------------------------------------------
_SECRET_RE = re.compile(
    r"\b(password|passwd|api[-_ ]?key|secret|bearer|private[-_ ]?key|"
    r"otp|pin|card\s+number|cvv)\b\s*[:=]\s*\S+",
    re.IGNORECASE,
)


def _reject_secret_like(text: str, what: str) -> None:
    if _SECRET_RE.search(text or ""):
        raise ValueError(f"{what} looks like a credential — memory never stores secrets")


def _new_entry(layer: str, key: str, *, source: str, confidence: float,
               ttl_s: int, now: float, **fields: Any) -> dict[str, Any]:
    if source not in SOURCES:
        raise ValueError(f"unknown memory source: {source}")
    if source == "model_knowledge":
        # Cap: model knowledge is never high confidence.
        confidence = min(confidence, MODEL_KNOWLEDGE_CONFIDENCE)
    if not 0.0 < confidence <= 1.0:
        raise ValueError("confidence must be in (0, 1]")
    entry: dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "layer": layer,
        "key": key,
        "source": source,
        "confidence": confidence,
        "created_at": now,
        "updated_at": now,
        "last_verified_at": now if source == "verified_live_observation" else None,
        "ttl_s": ttl_s,
        "sensitive": False,
        "requires_confirmation": False,
    }
    entry.update(fields)
    return entry


def _is_fresh(entry: dict[str, Any], now: float) -> bool:
    ts = entry.get("last_verified_at") or entry.get("updated_at") or entry.get("created_at")
    try:
        age = now - float(ts)
    except (TypeError, ValueError):
        return False
    return 0 <= age <= float(entry.get("ttl_s") or 0)


def _age_str(entry: dict[str, Any], now: float) -> str:
    ts = entry.get("last_verified_at") or entry.get("updated_at") or entry.get("created_at")
    try:
        age_s = max(0.0, now - float(ts))
    except (TypeError, ValueError):
        return "unknown age"
    if age_s < 60:
        return f"{int(age_s)}s ago"
    if age_s < 3600:
        return f"{int(age_s // 60)} min ago"
    if age_s < 86400:
        return f"{age_s / 3600:.1f}h ago"
    return f"{age_s / 86400:.1f} days ago"


# ---------------------------------------------------------------------------
# Seed data — source="model_knowledge", confidence 0.6, labelled as such.
# These are planner model knowledge, NOT verified live facts. A seed
# entry must never be presented as verified live; the fast-path
# result always carries its source + confidence so the caller (and
# the demo) can say so out loud.
# ---------------------------------------------------------------------------
def _site(key: str, domain: str, what: str, aliases: list[str], now: float) -> dict[str, Any]:
    return _new_entry(
        "semantic", key, source="model_knowledge", confidence=MODEL_KNOWLEDGE_CONFIDENCE,
        ttl_s=STABLE_TTL_S, now=now,
        kind="site", aliases=aliases, title=key, domain=domain,
        url=f"https://{domain}", summary=f"{key} — {domain}, {what}.",
        description=what,
    )


def _topic(key: str, explanation: str, facts: list[str], diagram_mermaid: str,
           diagram_nodes: list[dict[str, str]], aliases: list[str], now: float) -> dict[str, Any]:
    return _new_entry(
        "semantic", key, source="model_knowledge", confidence=MODEL_KNOWLEDGE_CONFIDENCE,
        ttl_s=STABLE_TTL_S, now=now,
        kind="topic", aliases=aliases, title=key,
        explanation=explanation, facts=facts,
        diagram={"kind": "mermaid", "mermaid": diagram_mermaid, "nodes": diagram_nodes},
    )


SEED_SITES: list[tuple[str, str, str, list[str]]] = [
    ("LeetCode", "leetcode.com", "coding practice platform with interview problems",
     ["leetcode", "leet code", "leet-code"]),
    ("Flipkart", "flipkart.com", "Indian e-commerce marketplace",
     ["flipkart", "flip kart"]),
    ("Amazon India", "amazon.in", "Indian e-commerce marketplace",
     ["amazon", "amazon india", "amazon.in"]),
    ("Google", "google.com", "search engine",
     ["google", "google search"]),
    ("Wikipedia", "wikipedia.org", "free online encyclopedia",
     ["wikipedia", "wiki"]),
    ("GitHub", "github.com", "code hosting and collaboration platform",
     ["github", "git hub"]),
    ("Internshala", "internshala.com", "Indian internship and job portal",
     ["internshala", "intern shala"]),
    ("LinkedIn", "linkedin.com", "professional networking and job platform",
     ["linkedin", "linked in"]),
    ("HackerRank", "hackerrank.com", "coding challenge and hiring platform",
     ["hackerrank", "hacker rank"]),
    ("Unstop", "unstop.com", "Indian competitions, hackathons and jobs platform",
     ["unstop", "dare2compete"]),
    ("YouTube", "youtube.com", "video sharing platform",
     ["youtube", "you tube"]),
    ("Stack Overflow", "stackoverflow.com", "programming question-and-answer site",
     ["stack overflow", "stackoverflow"]),
    ("GeeksforGeeks", "geeksforgeeks.org", "computer science tutorials and coding practice",
     ["geeksforgeeks", "gfg", "geeks for geeks"]),
    ("CodeChef", "codechef.com", "competitive programming platform",
     ["codechef", "code chef"]),
    ("Codeforces", "codeforces.com", "competitive programming contests platform",
     ["codeforces", "code forces"]),
    ("Naukri", "naukri.com", "Indian job portal",
     ["naukri", "naukri.com"]),
    ("Indeed", "indeed.com", "job search engine",
     ["indeed"]),
    ("Coursera", "coursera.org", "online courses platform",
     ["coursera"]),
    ("MDN Web Docs", "developer.mozilla.org", "web development documentation by Mozilla",
     ["mdn", "mdn web docs", "mozilla developer network"]),
    ("ChatGPT", "chatgpt.com", "AI chatbot by OpenAI",
     ["chatgpt", "chat gpt", "openai"]),
]

SEED_TOPICS: list[dict[str, Any]] = [
    {
        "key": "recursion",
        "explanation": (
            "Recursion is when a function calls itself to solve a smaller version of the same problem. "
            "Every recursive function needs two parts: a base case that stops the recursion, and a "
            "recursive case that moves towards the base case. Each call waits on the call stack until "
            "the base case returns, then the results combine on the way back up."
        ),
        "facts": [
            "Base case: the input so small the answer is direct (e.g. factorial(0) = 1).",
            "Recursive case: the function calls itself with a smaller input (e.g. factorial(n) = n * factorial(n-1)).",
            "Missing base case causes infinite recursion and a stack overflow.",
            "Recursion trades call-stack memory for simpler code on tree/graph problems.",
        ],
        "diagram_mermaid": (
            "flowchart TD\n"
            '    Call["factorial(n)"] --> Base{"n == 0?"} \n'
            '    Base -->|yes| Ret["return 1"]\n'
            '    Base -->|no| Rec["return n * factorial(n-1)"]\n'
            '    Rec --> Call'
        ),
        "diagram_nodes": [
            {"from": "factorial(n)", "to": "base case check (n == 0?)", "label": "call"},
            {"from": "base case check (n == 0?)", "to": "return 1", "label": "yes"},
            {"from": "base case check (n == 0?)", "to": "factorial(n-1)", "label": "no"},
            {"from": "factorial(n-1)", "to": "return n * result", "label": "unwind"},
        ],
        "aliases": ["recursion", "recursive function", "recursive"],
    },
    {
        "key": "browser agents",
        "explanation": (
            "A browser agent is software that perceives a web page (its elements, text and layout), "
            "plans the next action, acts through the browser (click, type, navigate), and verifies the "
            "result before planning again. The loop is observe → plan → act → verify. A privacy-first "
            "agent redacts sensitive data on-device before anything leaves the machine."
        ),
        "facts": [
            "Observe: the agent reads the page's accessibility tree / interactive elements.",
            "Plan: a planner model picks one action at a time, with a step cap.",
            "Act: actions go through the browser extension driver, never raw page scripts.",
            "Verify: after each action the agent checks the page actually changed as expected.",
            "Privacy: PII is detected and redacted locally before any planner call.",
        ],
        "diagram_mermaid": (
            "flowchart TD\n"
            '    Obs["Observe page"] --> Plan["Plan next action"]\n'
            '    Plan --> Act["Act in browser"]\n'
            '    Act --> Ver["Verify result"]\n'
            '    Ver --> Obs\n'
            '    Ver -->|done / failed| End["Stop and report"]'
        ),
        "diagram_nodes": [
            {"from": "Observe page", "to": "Plan next action", "label": "elements + text"},
            {"from": "Plan next action", "to": "Act in browser", "label": "one action"},
            {"from": "Act in browser", "to": "Verify result", "label": "click / type / navigate"},
            {"from": "Verify result", "to": "Observe page", "label": "not done"},
        ],
        "aliases": ["browser agents", "browser agent", "web agent", "ai browser agent"],
    },
    {
        "key": "operating systems",
        "explanation": (
            "An operating system manages a computer's hardware and provides services to programs. "
            "Its core jobs are process management (scheduling which program runs), memory management "
            "(giving each process its own virtual address space), file systems, and device drivers. "
            "Programs talk to the kernel only through system calls."
        ),
        "facts": [
            "Process scheduling decides which ready process gets the CPU next.",
            "Virtual memory isolates processes and lets each use more memory than RAM holds.",
            "A system call is the controlled doorway from user mode into kernel mode.",
            "Deadlock needs four conditions at once: mutual exclusion, hold-and-wait, no preemption, circular wait.",
        ],
        "diagram_mermaid": (
            "flowchart TD\n"
            '    UserApp["User Applications"] --> SysCall["System Call Interface"]\n'
            '    SysCall --> Kernel["OS Kernel Core"]\n'
            '    Kernel --> PM["Process Manager & Scheduler"]\n'
            '    Kernel --> MM["Virtual Memory Manager"]\n'
            '    Kernel --> FS["VFS & File Systems"]\n'
            '    PM --> HW["Hardware"]\n'
            '    MM --> HW\n'
            '    FS --> HW'
        ),
        "diagram_nodes": [
            {"from": "User Applications", "to": "System Call Interface", "label": "syscall"},
            {"from": "System Call Interface", "to": "OS Kernel Core", "label": ""},
            {"from": "OS Kernel Core", "to": "Process Manager & Scheduler", "label": ""},
            {"from": "OS Kernel Core", "to": "Virtual Memory Manager", "label": ""},
        ],
        "aliases": ["operating systems", "operating system", "os", "os concepts"],
    },
    {
        "key": "DBMS",
        "explanation": (
            "A database management system stores, retrieves and manages structured data. It gives "
            "many users safe concurrent access through transactions that are ACID: Atomic (all or "
            "nothing), Consistent, Isolated, and Durable. SQL is the language used to query it, and "
            "indexes trade extra storage and slower writes for much faster lookups."
        ),
        "facts": [
            "ACID: Atomicity, Consistency, Isolation, Durability.",
            "A primary key uniquely identifies each row; a foreign key links rows across tables.",
            "Normalisation removes redundancy; denormalisation trades redundancy for read speed.",
            "An index is a separate lookup structure (often a B-tree) over a column.",
        ],
        "diagram_mermaid": (
            "flowchart TD\n"
            '    App["Application"] --> DBMS["DBMS"]\n'
            '    DBMS --> TM["Transaction Manager (ACID)"]\n'
            '    DBMS --> SM["Storage Manager"]\n'
            '    TM --> Log["Write-Ahead Log"]\n'
            '    SM --> Tables["Tables + Indexes"]'
        ),
        "diagram_nodes": [
            {"from": "Application", "to": "DBMS", "label": "SQL"},
            {"from": "DBMS", "to": "Transaction Manager (ACID)", "label": ""},
            {"from": "DBMS", "to": "Storage Manager", "label": ""},
            {"from": "Storage Manager", "to": "Tables + Indexes", "label": ""},
        ],
        "aliases": ["dbms", "database management system", "databases", "database"],
    },
    {
        "key": "computer networks",
        "explanation": (
            "Computer networks move data between machines in packets. The OSI model layers the job: "
            "physical, data link, network (IP addressing and routing), transport (TCP reliability or "
            "UDP speed), and application (HTTP, DNS). TCP guarantees ordered, reliable delivery by "
            "acknowledging packets and retransmitting lost ones."
        ),
        "facts": [
            "IP addresses identify hosts; DNS maps names like leetcode.com to IPs.",
            "TCP is reliable and ordered; UDP is fast and connectionless.",
            "The three-way handshake (SYN, SYN-ACK, ACK) opens a TCP connection.",
            "HTTP runs on top of TCP; HTTPS adds TLS encryption.",
        ],
        "diagram_mermaid": (
            "flowchart TD\n"
            '    L7["Application Layer (HTTP, DNS)"] --> L4["Transport Layer (TCP, UDP)"]\n'
            '    L4 --> L3["Network Layer (IP, routing)"]\n'
            '    L3 --> L2["Data Link Layer (Ethernet, Wi-Fi)"]\n'
            '    L2 --> L1["Physical Layer (fiber, radio)"]'
        ),
        "diagram_nodes": [
            {"from": "Application Layer (HTTP, DNS)", "to": "Transport Layer (TCP, UDP)", "label": ""},
            {"from": "Transport Layer (TCP, UDP)", "to": "Network Layer (IP, routing)", "label": ""},
            {"from": "Network Layer (IP, routing)", "to": "Data Link Layer (Ethernet, Wi-Fi)", "label": ""},
        ],
        "aliases": ["computer networks", "computer network", "cn", "networking", "osi model"],
    },
    {
        "key": "OOPs",
        "explanation": (
            "Object-oriented programming organises code around objects that bundle data and the "
            "functions that work on it. Its four pillars are encapsulation (hide internals behind "
            "an interface), abstraction (expose only what matters), inheritance (a class reuses and "
            "extends another), and polymorphism (one interface, many implementations)."
        ),
        "facts": [
            "Encapsulation: private fields, public methods — internals can change safely.",
            "Inheritance: a subclass gets the parent's behaviour and can override it.",
            "Polymorphism: the same method call behaves differently per object type.",
            "Abstraction: an interface or abstract class states what, not how.",
        ],
        "diagram_mermaid": (
            "flowchart TD\n"
            '    OOP["OOP"] --> Enc["Encapsulation"]\n'
            '    OOP --> Abs["Abstraction"]\n'
            '    OOP --> Inh["Inheritance"]\n'
            '    OOP --> Poly["Polymorphism"]\n'
            '    Inh --> Child["Child class extends Parent"]'
        ),
        "diagram_nodes": [
            {"from": "OOP", "to": "Encapsulation", "label": "hide internals"},
            {"from": "OOP", "to": "Abstraction", "label": "what, not how"},
            {"from": "OOP", "to": "Inheritance", "label": "reuse + extend"},
            {"from": "OOP", "to": "Polymorphism", "label": "one interface, many forms"},
        ],
        "aliases": ["oops", "oop", "object oriented programming", "oops concepts"],
    },
    {
        "key": "deep learning",
        "explanation": (
            "Deep learning trains multi-layer neural networks on data. Each layer transforms its "
            "input, and training adjusts the weights by backpropagation: the loss is measured at "
            "the output, gradients are computed backwards through the layers, and an optimizer "
            "nudges the weights to reduce the loss. More data and more compute generally help, but "
            "only with the right architecture and regularisation."
        ),
        "facts": [
            "A neuron computes a weighted sum of inputs, then a non-linear activation.",
            "Backpropagation applies the chain rule to get each weight's gradient.",
            "Overfitting is memorising training data; dropout and validation data fight it.",
            "Transformers replaced recurrence with self-attention for sequences.",
        ],
        "diagram_mermaid": (
            "flowchart TD\n"
            '    In["Input data"] --> H1["Hidden layer 1"]\n'
            '    H1 --> H2["Hidden layer 2"]\n'
            '    H2 --> Out["Output + Loss"]\n'
            '    Out --> Back["Backpropagation (gradients)"]\n'
            '    Back --> H1'
        ),
        "diagram_nodes": [
            {"from": "Input data", "to": "Hidden layer 1", "label": ""},
            {"from": "Hidden layer 1", "to": "Hidden layer 2", "label": ""},
            {"from": "Hidden layer 2", "to": "Output + Loss", "label": ""},
            {"from": "Output + Loss", "to": "Backpropagation (gradients)", "label": "loss"},
        ],
        "aliases": ["deep learning", "dl", "neural networks", "neural network"],
    },
    {
        "key": "transformers",
        "explanation": (
            "The Transformer is the architecture behind modern language models. Its core is "
            "self-attention: each token looks at every other token and decides how much each one "
            "matters for its own representation. Stacked encoder/decoder blocks with feed-forward "
            "layers and positional encodings let it process sequences in parallel instead of one "
            "token at a time."
        ),
        "facts": [
            "Self-attention: queries, keys and values; attention = softmax(QK^T / sqrt(d)) V.",
            "Multi-head attention runs several attention computations in parallel.",
            "Positional encoding tells the model the order of tokens.",
            "Parallel processing is why Transformers train far faster than RNNs.",
        ],
        "diagram_mermaid": (
            "flowchart TD\n"
            '    In["Input Tokens"] --> Emb["Input Embedding + Positional Encoding"]\n'
            '    Emb --> MHA["Multi-Head Self-Attention"]\n'
            '    MHA --> Add1["Add & Norm"]\n'
            '    Add1 --> FFN["Position-wise Feed Forward"]\n'
            '    FFN --> Add2["Add & Norm"]\n'
            '    Add2 --> Lin["Linear + Softmax"]'
        ),
        "diagram_nodes": [
            {"from": "Input Tokens", "to": "Input Embedding + Positional Encoding", "label": ""},
            {"from": "Input Embedding + Positional Encoding", "to": "Multi-Head Self-Attention", "label": ""},
            {"from": "Multi-Head Self-Attention", "to": "Add & Norm", "label": ""},
            {"from": "Add & Norm", "to": "Position-wise Feed Forward", "label": ""},
        ],
        "aliases": ["transformers", "transformer", "attention", "self-attention", "attention mechanism"],
    },
    {
        "key": "dynamic programming",
        "explanation": (
            "Dynamic programming solves a problem by breaking it into overlapping subproblems, "
            "solving each once, and storing the results. Memoisation stores results top-down as "
            "they are computed; tabulation builds them bottom-up in a table. It applies when a "
            "problem has optimal substructure and overlapping subproblems."
        ),
        "facts": [
            "Overlapping subproblems: the same subproblem is solved many times in naive recursion.",
            "Memoisation: top-down recursion + a cache; tabulation: bottom-up table.",
            "Classic examples: Fibonacci, knapsack, longest common subsequence.",
            "DP trades memory for time — usually from exponential to polynomial.",
        ],
        "diagram_mermaid": (
            "flowchart TD\n"
            '    P["Problem"] --> Sub["Overlapping subproblems"]\n'
            '    Sub --> Cache["Solve once, store in table"]\n'
            '    Cache --> Reuse["Reuse stored results"]\n'
            '    Reuse --> Ans["Optimal answer"]'
        ),
        "diagram_nodes": [
            {"from": "Problem", "to": "Overlapping subproblems", "label": "split"},
            {"from": "Overlapping subproblems", "to": "Solve once, store in table", "label": ""},
            {"from": "Solve once, store in table", "to": "Reuse stored results", "label": ""},
        ],
        "aliases": ["dynamic programming", "dp", "memoisation", "memoization"],
    },
    {
        "key": "git",
        "explanation": (
            "Git is a distributed version-control system. It snapshots the state of files as "
            "commits, organised on branches that can be merged. Every clone holds the full "
            "history, so work continues offline and merges happen between repositories. A commit "
            "is identified by its hash, and the working tree, staging area and repository are the "
            "three states a change moves through."
        ),
        "facts": [
            "Working tree -> staging area (git add) -> repository (git commit).",
            "Branches are cheap pointers to commits; merging combines histories.",
            "git pull fetches and merges; git fetch only downloads.",
            "A merge conflict is resolved by hand, then committed.",
        ],
        "diagram_mermaid": (
            "flowchart LR\n"
            '    WT["Working tree"] --> SA["Staging area"]\n'
            '    SA --> Repo["Repository (commits)"]\n'
            '    Repo --> Remote["Remote (origin)"]'
        ),
        "diagram_nodes": [
            {"from": "Working tree", "to": "Staging area", "label": "git add"},
            {"from": "Staging area", "to": "Repository (commits)", "label": "git commit"},
            {"from": "Repository (commits)", "to": "Remote (origin)", "label": "git push"},
        ],
        "aliases": ["git", "version control", "github workflow"],
    },
]

SEED_PROCEDURES: list[dict[str, Any]] = [
    {
        "key": "check price on Flipkart",
        "site": "flipkart.com",
        "steps": [
            {"action": "navigate", "value": "https://www.flipkart.com/search?q={query}",
             "verify": "url contains flipkart.com"},
            {"action": "click", "ref": "e0", "selector_hint": "link",
             "verify": "element present"},
        ],
        "params": ["query"],
        "aliases": ["check price on flipkart", "flipkart price", "price on flipkart"],
    },
    {
        "key": "open a LeetCode problem",
        "site": "leetcode.com",
        "steps": [
            {"action": "navigate", "value": "https://leetcode.com/problemset/",
             "verify": "url contains leetcode.com"},
            {"action": "type", "ref": "e0", "selector_hint": "textbox",
             "value": "{query}", "verify": "element present"},
        ],
        "params": ["query"],
        "aliases": ["open leetcode problem", "leetcode problem", "open a leetcode problem"],
    },
]


def build_seed_entries(now: Optional[float] = None) -> list[dict[str, Any]]:
    """All seeded semantic + procedural entries (model_knowledge, 0.6)."""
    now = time.time() if now is None else now
    entries: list[dict[str, Any]] = []
    for key, domain, what, aliases in SEED_SITES:
        entries.append(_site(key, domain, what, aliases, now))
    for topic in SEED_TOPICS:
        entries.append(_topic(
            topic["key"], topic["explanation"], topic["facts"],
            topic["diagram_mermaid"], topic["diagram_nodes"], topic["aliases"], now,
        ))
    for proc in SEED_PROCEDURES:
        entries.append(_new_entry(
            "procedural", proc["key"], source="model_knowledge",
            confidence=MODEL_KNOWLEDGE_CONFIDENCE, ttl_s=PROCEDURE_TTL_S, now=now,
            kind="procedure", site=proc["site"], steps=proc["steps"],
            params=proc["params"], aliases=proc["aliases"],
            sensitive=False, requires_confirmation=True,
        ))
    return entries


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------
class AgentMemory:
    """JSON-backed store for the three layers. One instance per path;
    ``load()`` re-reads the file so a second process's writes are seen.
    """

    def __init__(self, path: Optional[str | Path] = None):
        self.path = Path(path) if path is not None else default_store_path()
        self.entries: list[dict[str, Any]] = []
        self.loaded = False

    def load(self) -> "AgentMemory":
        if self.path.exists():
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            self.entries = list(data.get("entries") or [])
        else:
            self.entries = []
        self.loaded = True
        return self

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": _STORE_VERSION, "entries": self.entries}
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, self.path)

    def add(self, entry: dict[str, Any]) -> dict[str, Any]:
        if not self.loaded:
            self.load()
        self.entries = [e for e in self.entries if e.get("id") != entry.get("id")]
        self.entries.append(entry)
        self.save()
        return entry

    def by_layer(self, layer: str) -> list[dict[str, Any]]:
        if not self.loaded:
            self.load()
        return [e for e in self.entries if e.get("layer") == layer]

    def count_by_layer(self) -> dict[str, int]:
        if not self.loaded:
            self.load()
        out: dict[str, int] = {}
        for e in self.entries:
            out[e.get("layer", "?")] = out.get(e.get("layer", "?"), 0) + 1
        return out


def seed_store(path: Optional[str | Path] = None, *, now: Optional[float] = None,
               overwrite: bool = False) -> AgentMemory:
    """Create (or, with overwrite=True, rebuild) the store with the
    seeded semantic + procedural entries. Episodic entries are never
    seeded — they only come from real runs."""
    store = AgentMemory(path)
    if store.path.exists() and not overwrite:
        store.load()
        return store
    store.entries = build_seed_entries(now=now)
    store.loaded = True
    store.save()
    return store


# ---------------------------------------------------------------------------
# Learning (episodic + procedural, from real runs only)
# ---------------------------------------------------------------------------
def learn_from_observation(store: AgentMemory, *, kind: str, key: str,
                           summary: str, task_id: str = "",
                           url: str = "", price: Optional[float] = None,
                           currency: str = "INR", item: str = "",
                           source: str = "verified_live_observation",
                           now: Optional[float] = None) -> dict[str, Any]:
    """Record one episodic entry: something the agent itself observed
    or did. ``kind`` is "price" | "visit" | "task_outcome".
    Prices get the 1-hour TTL; everything else 24h. Rejects secret-like
    text and refuses to store a price without a URL/item context."""
    now = time.time() if now is None else now
    _reject_secret_like(summary, "episodic summary")
    _reject_secret_like(item, "episodic item")
    if kind == "price" and price is None:
        raise ValueError("a price episode needs a price value")
    ttl = PRICE_TTL_S if kind == "price" else EPISODIC_TTL_S
    entry = _new_entry(
        "episodic", key, source=source,
        confidence=VERIFIED_CONFIDENCE if source == "verified_live_observation" else MODEL_KNOWLEDGE_CONFIDENCE,
        ttl_s=ttl, now=now,
        kind=kind, summary=summary, task_id=task_id, url=url,
        price=price, currency=currency, item=item or key,
    )
    return store.add(entry)


def learn_procedure(store: AgentMemory, *, key: str, site: str,
                    steps: list[dict[str, Any]], source_task_id: str,
                    verified: bool, aliases: Optional[list[str]] = None,
                    params: Optional[list[str]] = None,
                    now: Optional[float] = None) -> dict[str, Any]:
    """Store a procedure learned from a run. ``verified`` must be True
    — a procedure is only ever learned from a *successful, verified*
    run, never from a failed one. Steps are checked: no consequential
    action (submit/send/pay/delete/purchase/checkout) may be stored,
    and every step needs a ``verify`` condition."""
    if not verified:
        raise ValueError("refusing to learn a procedure from an unverified run")
    if not source_task_id:
        raise ValueError("a learned procedure needs its source task id")
    banned = {"submit", "send", "pay", "purchase", "checkout", "delete", "confirm"}
    for i, step in enumerate(steps or []):
        action = str((step or {}).get("action") or "").strip().lower()
        if action in banned:
            raise ValueError(f"step {i + 1}: consequential action '{action}' is never stored as a procedure")
        if not str((step or {}).get("verify") or "").strip():
            raise ValueError(f"step {i + 1}: missing verify condition")
    now = time.time() if now is None else now
    entry = _new_entry(
        "procedural", key, source="verified_live_observation",
        confidence=VERIFIED_CONFIDENCE, ttl_s=PROCEDURE_TTL_S, now=now,
        kind="procedure", site=site, steps=list(steps or []),
        params=list(params or []), aliases=list(aliases or []),
        source_task_id=source_task_id, sensitive=False,
        requires_confirmation=True,
    )
    return store.add(entry)


# ---------------------------------------------------------------------------
# Recall
# ---------------------------------------------------------------------------
def recall_semantic(store: AgentMemory, instruction: str,
                    *, now: Optional[float] = None,
                    kind: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Best fresh semantic entry for the instruction, or None.

    Semantic, not exact-key: the query's tokens are matched against
    each entry's key + title + aliases. An entry matches only when
    every key token of at least one alias (or the key itself) appears
    in the query — so "leet code" matches LeetCode, but "code" alone
    does not match every coding site. Stale or below-confidence
    entries never match. Unknown topics return None.
    """
    now = time.time() if now is None else now
    query = _tokens(instruction)
    if not query:
        return None
    best: Optional[dict[str, Any]] = None
    best_score = 0.0
    for entry in store.by_layer("semantic"):
        if kind and entry.get("kind") != kind:
            continue
        if float(entry.get("confidence") or 0) < FAST_PATH_MIN_CONFIDENCE:
            continue
        if not _is_fresh(entry, now):
            continue
        # Score per alias: an alias matches when ALL its key tokens
        # are in the query. Take the best alias score.
        alias_scores = []
        for cand in [entry.get("key") or ""] + list(entry.get("aliases") or []):
            kt = _key_tokens(str(cand))
            if kt:
                alias_scores.append(_match_score(query, kt))
        score = max(alias_scores) if alias_scores else 0.0
        if score >= 1.0 and score >= best_score:
            # Prefer the more specific entry on ties (more key tokens).
            if best is None or score > best_score or len(_entry_tokens(entry)) >= len(_entry_tokens(best)):
                best, best_score = entry, score
    return best


def _price_freshness(entry: dict[str, Any], now: float) -> dict[str, Any]:
    """Freshness verdict for a price episode. A price older than 1h
    is STALE and must be re-checked live — it is never served as
    current.

    Stream 4 (Phase 2 M7): freshness requires ``last_verified_at``
    — the time a live observation actually verified the price. A
    write time (``updated_at`` / ``created_at``) is NOT verification:
    a price episode that was never live-verified counts as stale
    even if it was written minutes ago.
    """
    ts = entry.get("last_verified_at")
    if ts is None:
        return {"fresh": False, "stale": True, "age_s": None,
                "reason": "price was never live-verified (no last_verified_at) — treat as stale"}
    try:
        age_s = now - float(ts)
    except (TypeError, ValueError):
        return {"fresh": False, "stale": True, "age_s": None,
                "reason": "price entry has no usable timestamp — treat as stale"}
    if 0 <= age_s <= PRICE_TTL_S:
        return {"fresh": True, "stale": False, "age_s": age_s,
                "reason": f"price seen {age_s / 60:.0f} min ago (fresh within 1h)"}
    return {"fresh": False, "stale": True, "age_s": age_s,
            "reason": f"price seen {age_s / 3600:.1f}h ago (older than 1h) — re-check live"}


def recall_procedure(store: AgentMemory, instruction: str,
                     *, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """Best fresh procedure for the instruction, or None. The result
    ALWAYS carries ``requires_confirmation=True`` and
    ``auto_execute=False``: a stored procedure is a head start for
    the planner, never something the agent runs blindly, and it never
    bypasses the confirmation / takeover gate."""
    now = time.time() if now is None else now
    query = _tokens(instruction)
    if not query:
        return None
    best: Optional[dict[str, Any]] = None
    best_score = 0.0
    for entry in store.by_layer("procedural"):
        if float(entry.get("confidence") or 0) < FAST_PATH_MIN_CONFIDENCE:
            continue
        if not _is_fresh(entry, now):
            continue
        alias_scores = []
        for cand in [entry.get("key") or ""] + list(entry.get("aliases") or []):
            kt = _key_tokens(str(cand))
            if kt:
                alias_scores.append(_match_score(query, kt))
        score = max(alias_scores) if alias_scores else 0.0
        if score >= 1.0 and score >= best_score:
            best, best_score = entry, score
    if best is None:
        return None
    out = dict(best)
    out["requires_confirmation"] = True
    out["auto_execute"] = False
    return out


# ---------------------------------------------------------------------------
# Memory-first fast path
# ---------------------------------------------------------------------------
def recall_fast_path(instruction: str, store: Optional[AgentMemory] = None,
                     *, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """Consult memory BEFORE planner / research / browser.

    Returns a result dict (0 planner calls, 0 browser calls) or None
    when memory cannot answer — the caller then falls back to the
    normal research/browser path. Every result carries ``source``,
    ``confidence``, ``planner_calls`` (always 0) and
    ``served_from`` ("agent_memory"). Sensitive actions return None
    here, always. Unknown topics return None ("I don't know").

    Result ``kind`` values: "site" | "topic" | "price" |
    "price_stale" | "procedure". A "price_stale" result is NOT a
    current price: it says the last-seen price and sets
    ``fallback_to_live=True`` so the caller triggers a live check.
    """
    now = time.time() if now is None else now
    text = (instruction or "").strip()
    if not text:
        return None
    if is_sensitive_action(text):
        return None
    store = store or AgentMemory().load()

    # (1) Live price read — episodic, 1h freshness, never stale-as-current.
    if _PRICE_READ_RE.search(text):
        query = _tokens(text)
        best: Optional[dict[str, Any]] = None
        best_score = 0.0
        for entry in store.by_layer("episodic"):
            if entry.get("kind") != "price":
                continue
            item_tokens = _key_tokens(str(entry.get("item") or entry.get("key") or ""))
            score = _match_score(query, item_tokens) if item_tokens else 0.0
            if score >= 1.0 and score >= best_score:
                best, best_score = entry, score
        if best is not None:
            # A matching price episode exists: fresh -> serve it,
            # stale -> last-seen note + live re-check. Either way the
            # price branch owns the answer.
            verdict = _price_freshness(best, now)
            price = best.get("price")
            seen = _age_str(best, now)
            if verdict["fresh"]:
                return {
                    "kind": "price", "served_from": "agent_memory",
                    "planner_calls": 0, "browser_calls": 0,
                    "source": best.get("source"), "confidence": best.get("confidence"),
                    "item": best.get("item"), "price": price,
                    "currency": best.get("currency") or "INR",
                    "url": best.get("url") or "",
                    "last_seen": seen, "fresh": True, "fallback_to_live": False,
                    "answer": (
                        f"Last verified price for {best.get('item')}: "
                        f"₹{price:,.0f} ({seen}, fresh within 1h) — from memory, "
                        f"no browser check needed."
                    ),
                }
            # Stream 4 (Phase 2 M1): the stale note states the fact
            # and stops. It must NOT promise a re-check — whether a
            # live check runs is decided by the caller, and a price
            # question with no URL that classifies NON_BROWSER (or
            # one that hits the HTTP dead end) never re-checks. The
            # "Re-checking live…" line belongs to the branch that
            # actually starts the live check (see agentLoop
            # _memory_fast_path / the price branch patch spec).
            # Stream 4 (Phase 2 M7): a price that was never
            # live-verified says so — its write time is not a
            # verification time.
            if best.get("last_verified_at") is None:
                stale_answer = (
                    f"Last seen ₹{price:,.0f} for {best.get('item')} "
                    f"(recorded {seen}, never live-verified) — "
                    f"that price is stale so it is NOT current."
                )
            else:
                stale_answer = (
                    f"Last seen ₹{price:,.0f} for {best.get('item')} at {seen} — "
                    f"that price is stale (>1h old) so it is NOT current."
                )
            return {
                "kind": "price_stale", "served_from": "agent_memory",
                "planner_calls": 0, "browser_calls": 0,
                "source": best.get("source"), "confidence": best.get("confidence"),
                "item": best.get("item"), "price": price,
                "currency": best.get("currency") or "INR",
                "url": best.get("url") or "",
                "last_seen": seen, "fresh": False, "fallback_to_live": True,
                "answer": stale_answer,
            }
        # No price episode for this item: fall through to site /
        # topic / procedure recall below, and to the live path if
        # nothing matches — a price question with no memory must
        # never be answered from an unrelated entry.

    # (2) Repeat of a known task -> stored procedure as a head start
    # (planner still runs it; confirmation gate still applies).
    # Checked BEFORE the bare site lookup: a task phrasing ("open a
    # LeetCode problem") is a task, not a site question, while a bare
    # site name ("LeetCode") matches no procedure and falls through.
    proc = recall_procedure(store, text, now=now)
    if proc is not None:
        return {
            "kind": "procedure", "served_from": "agent_memory",
            "planner_calls": 0, "browser_calls": 0,
            "source": proc.get("source"), "confidence": proc.get("confidence"),
            "key": proc.get("key"), "site": proc.get("site"),
            "steps": list(proc.get("steps") or []),
            "params": list(proc.get("params") or []),
            "requires_confirmation": True, "auto_execute": False,
            "answer": _label_model_knowledge(
                (
                    f"I have done '{proc.get('key')}' before ({_age_str(proc, now)}). "
                    f"Reusing the learned {len(proc.get('steps') or [])} steps as a "
                    f"head start — the planner still verifies each step, and "
                    f"nothing runs without confirmation."
                ),
                proc.get("source"),
            ),
        }

    # (3) Site name -> domain / location, instantly, no navigation.
    site = recall_semantic(store, text, now=now, kind="site")
    if site is not None:
        return {
            "kind": "site", "served_from": "agent_memory",
            "planner_calls": 0, "browser_calls": 0,
            "source": site.get("source"), "confidence": site.get("confidence"),
            "key": site.get("key"), "domain": site.get("domain"),
            "url": site.get("url"), "description": site.get("description"),
            # Stream 4 (M7): the unverified label is IN the chat text,
            # not only in the ``note`` field — the ``note`` stays for
            # callers that read it, but the user sees the label.
            "answer": _label_model_knowledge(
                site.get("summary") or "", site.get("source")
            ),
            "note": (
                "Source is planner model knowledge (confidence 0.6), not a "
                "verified live fact." if site.get("source") == "model_knowledge" else ""
            ),
        }

    # (4) Topic -> explanation + key facts + diagram spec, no research.
    topic = recall_semantic(store, text, now=now, kind="topic")
    if topic is not None:
        return {
            "kind": "topic", "served_from": "agent_memory",
            "planner_calls": 0, "browser_calls": 0,
            "source": topic.get("source"), "confidence": topic.get("confidence"),
            "key": topic.get("key"), "explanation": topic.get("explanation"),
            "facts": list(topic.get("facts") or []),
            "diagram": dict(topic.get("diagram") or {}),
            # Stream 4 (M7): same in-text label as the site answer.
            "answer": _label_model_knowledge(
                topic.get("explanation") or "", topic.get("source")
            ),
            "note": (
                "Explanation from stored agent memory (planner model "
                "knowledge, confidence 0.6) — not a fresh live research run."
                if topic.get("source") == "model_knowledge" else ""
            ),
        }

    # (5) Repeat of a completed task (non-price episode, fresh <24h).
    query = _tokens(text)
    for entry in store.by_layer("episodic"):
        if entry.get("kind") == "price":
            continue
        if not _is_fresh(entry, now):
            continue
        if _match_score(query, _key_tokens(str(entry.get("key") or ""))) >= 1.0:
            return {
                "kind": "episode", "served_from": "agent_memory",
                "planner_calls": 0, "browser_calls": 0,
                "source": entry.get("source"), "confidence": entry.get("confidence"),
                "key": entry.get("key"), "summary": entry.get("summary"),
                "last_seen": _age_str(entry, now), "fresh": True,
                "fallback_to_live": False,
                # Stream 4 (M7): a model-knowledge episode is labelled
                # in the text like every other fast-path answer.
                "answer": _label_model_knowledge(
                    f"Done before ({_age_str(entry, now)}): {entry.get('summary')}",
                    entry.get("source"),
                ),
            }
    return None


# ---------------------------------------------------------------------------
# Rendering a cached topic through the EXISTING research renderers
# ---------------------------------------------------------------------------
def build_knowledge_package(entry: dict[str, Any]):
    """Build a ResearchKnowledgePackage from a cached topic entry, so
    the existing renderers (markdown/docx/pdf/…) render it locally —
    no new research run, no new renderer. Claims are UNVERIFIED and
    the source is the memory entry itself, so the artifact can never
    be mistaken for fresh research."""
    from .research.models import (
        EvidenceClassification,
        EvidenceItem,
        ResearchClaim,
        ResearchKnowledgePackage,
        ResearchSubtopic,
        ResearchTopic,
        SourceReference,
        VisualAsset,
    )

    title = str(entry.get("key") or entry.get("title") or "topic")
    explanation = str(entry.get("explanation") or "")
    facts = list(entry.get("facts") or [])
    diagram = entry.get("diagram") or {}
    src = SourceReference(
        source_id="src_memory",
        url=str(entry.get("url") or "memory://agent_memory"),
        domain="agent_memory",
        title=f"Agent memory entry: {title}",
        reliability_score=float(entry.get("confidence") or 0.6),
        reliability_tier="unverified",
        metadata={"source": entry.get("source"), "entry_id": entry.get("id")},
    )
    pkg = ResearchKnowledgePackage(
        package_id=f"mem_{entry.get('id', 'unknown')[:8]}",
        topic=ResearchTopic(
            title=title,
            objective=f"Explain {title} from agent memory",
            scope="Stored knowledge only — no live research run",
            subtopics=[
                ResearchSubtopic(
                    subtopic_id="sub_1", title=title,
                    description=explanation, status="completed",
                    findings_summary=explanation,
                )
            ],
            keywords=[title],
            findings_summary=explanation,
        ),
        sources={"src_memory": src},
        metadata={"served_from": "agent_memory", "source": entry.get("source"),
                  "confidence": entry.get("confidence")},
    )
    for i, fact in enumerate(facts, start=1):
        ev_id = f"ev_{i}"
        pkg.evidence[ev_id] = EvidenceItem(
            evidence_id=ev_id, source_id="src_memory", quote=fact,
            confidence=float(entry.get("confidence") or 0.6),
        )
        pkg.claims[f"clm_{i}"] = ResearchClaim(
            claim_id=f"clm_{i}", statement=fact,
            classification=EvidenceClassification.UNVERIFIED,
            subtopic_id="sub_1", primary_source_id="src_memory",
            supporting_source_ids=["src_memory"], evidence_item_ids=[ev_id],
            confidence=float(entry.get("confidence") or 0.6),
        )
    if diagram.get("mermaid"):
        pkg.visuals.append(VisualAsset(
            asset_id="vis_1", asset_type="diagram",
            title=f"{title} — diagram",
            caption="Diagram from the stored memory entry (Mermaid, in the markdown artifact).",
            url_or_path=None, is_generated=True,
            metadata={"mermaid": diagram["mermaid"],
                      "nodes": diagram.get("nodes") or []},
        ))
    return pkg


def render_topic_artifact(entry: dict[str, Any], output_path: str,
                          deliverable_format: str = "markdown") -> str:
    """Render a cached topic entry to a file with the existing
    renderer for ``deliverable_format``. Returns the output path."""
    from .research.renderers import render_artifact

    pkg = build_knowledge_package(entry)
    return render_artifact(pkg, deliverable_format, output_path)
