"""engine/governance_event_shield.py — Real-Time LODR Corporate-Governance Event-Risk Shield.

Classifies untrusted exchange RSS / filing disclosures strictly deterministically
(zero LLM calls, prompt-injection sanitized via ``agent.prompt_security``) to catch
sudden governance red flags *before* lagging quarterly financial statements reflect them:
  - AUDITOR_RESIGNATION (statutory auditor resignation / adverse remark / disclaimer)
  - FORENSIC_OR_REGULATORY_ACTION (SEBI interim order, forensic audit, show-cause, debarment)
  - RELATED_PARTY_OR_RESTATEMENT (financial restatement, whistleblower, material misstatement)
  - PROMOTER_PLEDGE_OR_CREDIT_STRESS (pledge invocation, default, NCLT/CIRP, downgrade to D)

Zero Fabrication & Exit Safety:
  - Empty/missing filings yield status="UNAVAILABLE" (never "CLEAN").
  - Explicit negation/release phrases ("no qualification", "release of pledge") suppress false flags.
  - Strictly causal ``first_seen_at`` / ``published_at`` filtering prevents look-ahead bias.
  - Never blocks exit or risk-reduction monitoring on existing positions.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from agent.prompt_security import _ZERO_WIDTH_RE, detect_prompt_injection_signals
from config.constants import IST
from engine.alert_identity import canonical_alert_symbol

_NEGATION_GUARDS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bno\s+(?:audit\s+)?qualification\b", re.IGNORECASE),
    re.compile(r"\bunmodified\s+(?:audit\s+)?opinion\b", re.IGNORECASE),
    re.compile(r"\brelease\s+of\s+(?:share\s+)?pledge\b", re.IGNORECASE),
    re.compile(r"\bpledge\s+(?:released|revoked|closed)\b", re.IGNORECASE),
    re.compile(
        r"\bdisposal\s+of\s+sebi\s+(?:proceeding|case)\s+without\s+penalty\b", re.IGNORECASE
    ),
)

_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "AUDITOR_RESIGNATION",
        "CRITICAL",
        re.compile(
            r"\b(?:statutory\s+)?auditor(?:'s)?\s+(?:resign\w*|cessation|exit)\b"
            r"|\badverse\s+(?:audit\s+)?(?:opinion|remark)\b"
            r"|\bdisclaimer\s+of\s+opinion\b",
            re.IGNORECASE,
        ),
    ),
    (
        "FORENSIC_OR_REGULATORY_ACTION",
        "CRITICAL",
        re.compile(
            r"\bsebi\s+(?:interim|confirmatory|final)?\s*order\b"
            r"|\bforensic\s+audit\b"
            r"|\bshow[\s-]?cause\s+notice\b"
            r"|\b(?:debar\w*|impound\w*)\s+by\s+sebi\b"
            r"|\bmarket\s+manipulation\s+(?:order|probe)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "RELATED_PARTY_OR_RESTATEMENT",
        "HIGH",
        re.compile(
            r"\brestatement\s+of\s+(?:financial|accounts|results)\b"
            r"|\bfinancial\s+restatement\b"
            r"|\bwhistle[\s-]?blower\b"
            r"|\b(?:material\s+)?misstatement\b"
            r"|\bfraud\w*\s+(?:detected|alleged|reporting)\b"
            r"|\brelated[\s-]?party\s+(?:diversion|irregularit\w*)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "PROMOTER_PLEDGE_OR_CREDIT_STRESS",
        "HIGH",
        re.compile(
            r"\binvocation\s+of\s+(?:promoter\s+)?pledge\b"
            r"|\bpledge\s+invoked\b"
            r"|\bnclt\b"
            r"|\binsolvency\s+(?:petition|proceedings|cirp)\b"
            r"|\bcirp\b"
            r"|\bdefault\s+(?:on|in)\s+(?:debt|loan|interest|repayment|bond)\b"
            r"|\bdowngrad\w*\s+to\s+(?:['\"]?d['\"]?|\bdefault\b)",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class GovernanceFilingFlag:
    symbol: str
    category: str
    severity: str  # CRITICAL | HIGH
    title_excerpt: str
    published_at: Optional[str] = None
    first_seen_at: Optional[str] = None
    source_entity: str = "NSE"
    source_url: Optional[str] = None
    prompt_injection_detected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class GovernanceShieldReport:
    symbol: str
    status: str  # CLEAR | ELEVATED_RISK | CRITICAL_RED_FLAG | UNAVAILABLE
    allow_fresh_entry: bool
    flags: list[dict[str, Any]] = field(default_factory=list)
    filings_evaluated: int = 0
    prompt_injection_hits: int = 0
    lookback_days: int = 30
    provenance: str = "UNAVAILABLE"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _parse_ts(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    txt = str(raw).strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(txt[:10], "%Y-%m-%d").replace(tzinfo=IST)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(timezone.utc)


def classify_governance_disclosure(
    title: str,
    *,
    symbol: str = "",
    details: str = "",
    published_at: Optional[str] = None,
    first_seen_at: Optional[str] = None,
    source_entity: str = "NSE",
    source_url: Optional[str] = None,
) -> Optional[GovernanceFilingFlag]:
    """Deterministically classify a single untrusted exchange filing/RSS text."""
    clean_title = _ZERO_WIDTH_RE.sub("", str(title or "")).strip()
    clean_details = _ZERO_WIDTH_RE.sub("", str(details or "")).strip()
    combined = f"{clean_title} {clean_details}".strip()
    if not combined:
        return None

    inj_hits = detect_prompt_injection_signals(combined)
    if any(pat.search(combined) for pat in _NEGATION_GUARDS):
        return None

    clean_sym = canonical_alert_symbol(symbol).upper() if symbol else ""
    for category, severity, pat in _RULES:
        if pat.search(combined):
            return GovernanceFilingFlag(
                symbol=clean_sym,
                category=category,
                severity=severity,
                title_excerpt=clean_title[:220],
                published_at=published_at,
                first_seen_at=first_seen_at,
                source_entity=str(source_entity or "NSE")[:32],
                source_url=str(source_url)[:300] if source_url else None,
                prompt_injection_detected=bool(inj_hits),
            )
    return None


def evaluate_governance_filings(
    symbol: str,
    filings: Optional[Sequence[dict[str, Any]]],
    *,
    as_of_dt: Optional[datetime] = None,
    lookback_days: int = 30,
) -> GovernanceShieldReport:
    """Causally evaluate corporate-governance filings for ``symbol`` within ``lookback_days``."""
    clean_sym = canonical_alert_symbol(symbol).upper()
    if filings is None:
        return GovernanceShieldReport(
            symbol=clean_sym,
            status="UNAVAILABLE",
            allow_fresh_entry=True,
            lookback_days=lookback_days,
            provenance="UNAVAILABLE",
        )

    ref = as_of_dt or datetime.now(IST)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=IST)
    ref_utc = ref.astimezone(timezone.utc)
    cutoff_utc = ref_utc - timedelta(days=max(1, int(lookback_days)))

    flags: list[dict[str, Any]] = []
    evaluated = 0
    inj_count = 0
    has_critical = False

    for item in filings:
        if not isinstance(item, dict):
            continue
        item_sym = canonical_alert_symbol(str(item.get("symbol") or clean_sym)).upper()
        if item_sym and clean_sym and item_sym != clean_sym:
            continue
        ts_raw = item.get("first_seen_at") or item.get("published_at") or item.get("date")
        ts_utc = _parse_ts(str(ts_raw) if ts_raw else None)
        # Strictly causal: exclude disclosures seen/published after as_of_dt or older than lookback
        if ts_utc is not None:
            if ts_utc > ref_utc or ts_utc < cutoff_utc:
                continue
        evaluated += 1
        title = str(item.get("title") or item.get("purpose") or item.get("headline") or "")
        details = str(item.get("details") or item.get("summary") or "")
        if detect_prompt_injection_signals(f"{title} {details}"):
            inj_count += 1
        hit = classify_governance_disclosure(
            title,
            symbol=clean_sym,
            details=details,
            published_at=item.get("published_at") or item.get("date"),
            first_seen_at=item.get("first_seen_at"),
            source_entity=str(item.get("source_entity") or "NSE"),
            source_url=item.get("source_url") or item.get("url"),
        )
        if hit is not None:
            flags.append(hit.to_dict())
            if hit.severity == "CRITICAL":
                has_critical = True

    if evaluated == 0 and len(filings) == 0:
        return GovernanceShieldReport(
            symbol=clean_sym,
            status="UNAVAILABLE",
            allow_fresh_entry=True,
            filings_evaluated=0,
            prompt_injection_hits=inj_count,
            lookback_days=lookback_days,
            provenance="EMPTY_FEED",
        )

    if has_critical:
        status = "CRITICAL_RED_FLAG"
        allow_entry = False
    elif flags:
        status = "ELEVATED_RISK"
        allow_entry = True
    else:
        status = "CLEAR"
        allow_entry = True

    return GovernanceShieldReport(
        symbol=clean_sym,
        status=status,
        allow_fresh_entry=allow_entry,
        flags=flags,
        filings_evaluated=evaluated,
        prompt_injection_hits=inj_count,
        lookback_days=lookback_days,
        provenance="EXCHANGE_DISCLOSURE_FEED",
    )
