"""Review the originally supplied evidence only. No relabelling from later prices."""

from collections import Counter, defaultdict
from decimal import Decimal


def view(packet, status="AVAILABLE"):
    refs = {bar["ref"]: tf for tf, bar in packet.get("frames", {}).items()
            if tf in ("1h", "4h") and bar.get("ref")}
    return dict(status=status, refs=refs)


def visible(frame):
    """Keep only the dispatch-time lookup needed to check the reply."""
    wave = frame.get("wave")
    if not wave or wave.get("mode") != "ASSIST":
        return None
    offered = view(wave.get("packet") or {}, wave["status"])
    if offered["status"] == "AVAILABLE":
        # Journal metadata alone cannot show that the provider received a card.
        body = " ".join(message["content"] for message in frame["messages"][2:])
        if not offered["refs"] or not offered["refs"].keys() <= set(body.split()):
            return view({}, "ERROR")
    return offered


def attribution(view, cite, *, held=False):
    """Only a validated, visible reference may contribute to the impact counts."""
    result = dict(status=view["status"])
    if cite is None:
        return result
    impacts = ("HOLD", "EXIT", "PROTECT", "REDUCE") if held else ("ENTRY", "SIZE", "EXIT", "WAIT")
    ref = cite.get("ref") if isinstance(cite, dict) else None
    tf = view["refs"].get(ref) if isinstance(ref, str) else None
    if view["status"] == "AVAILABLE" and tf and cite.get("impact") in impacts:
        result.update(tf=tf, impact=cite["impact"])
    else:
        result["unmatched"] = True
    return result


def decision(view, row, trial):
    notes = row.get("notes") or {}
    cite = None
    if row["outcome"] in ("ACCEPTED", "APPROVED"):
        if row["held"]:
            cite = notes.get("wave")
        elif trial and trial["status"] in ("WAIT", "PROPOSED"):
            cite = trial["proposal"].get("wave")
    result = attribution(view, cite, held=row["held"])
    # A rejected annotation is not the same as voluntarily ignoring the card.
    # A protective action can succeed even if the annotation alone was rejected.
    if notes.get("wave_issue") or row.get("planning_issue", "").startswith("WAVE_"):
        result["unmatched"] = True
    return result


def _counts(rows):
    status = Counter(r["wave"]["status"] for r in rows)
    impacts = Counter(r["wave"]["impact"] for r in rows if "impact" in r["wave"])
    available = status["AVAILABLE"]
    cited = sum(impacts.values())
    return dict(
        total=len(rows), available=available, unknown=status["UNKNOWN"], error=status["ERROR"],
        cited=cited, impacts=dict(impacts),
        coverage_pct=round(Decimal(100 * available) / len(rows), 2) if rows else None,
        cited_pct=round(Decimal(100 * cited) / available, 2) if available else None,
        waits=sum(r["action"] == "WAIT" and r["outcome"] == "ACCEPTED" for r in rows),
        rejected=sum(r["outcome"] == "REJECTED" for r in rows),
        unmatched=sum(bool(r["wave"].get("unmatched")) for r in rows),
    )


def summarize(rows, cases):
    """Separate accepted self-reports from realized outcomes and carry-in mandates."""
    plans = [r for r in rows if r.get("proposal_id") and not r.get("held") and "wave" in r]
    held = [r for r in rows if r.get("held") and "wave" in r]
    attempts = {r["proposal_id"]: r["wave"] for r in plans if r["outcome"] == "APPROVED"}
    groups = defaultdict(list)
    for case in cases:
        offered = attempts.get(case["proposal_id"])
        evidence = case.get("wave") or offered
        if not evidence:
            continue
        if offered and evidence != offered:
            evidence = dict(status="ERROR", unmatched=True)
        case["wave"] = evidence
        if "impact" in evidence:
            key = "cited"
        elif evidence["status"] == "AVAILABLE" and not evidence.get("unmatched"):
            key = "uncited"
        else:
            key = "unavailable"
        groups[key].append(case)
    if not (plans or held or groups):
        return None
    return dict(plans=_counts(plans), holding=_counts(held)), groups
