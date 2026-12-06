"""Localized consistency of an audio alignment (v1.4.0), separate from the global assessment.

The global assessment (``autosync.assess``) decides whether one offset and one
scale fit the subtitle as a whole. It cannot see a stretch of a few percent of
the entries that needs a different correction, such as the last 10–15 % of a
film moved by a few seconds. The analysis process therefore also aligns each
run of 5 % of the corrected entries on its own against the speech it already
detected (``sync_worker.localized``); this module classifies those
measurements. Nothing here is a probability.

A window *disagrees* with the correction when its fit within 0.3 s of the
correction keeps less than ``MAX_RETAINED`` of its best above-median fit and
that best fit lies at least ``MIN_DEVIATION_SECONDS`` away. These values and
the rule below were chosen on calibration media only and evaluated unchanged
on held-out media (docs/research/hybrid-auto-sync-feasibility.md, method B):

* **mismatch** – two consecutive (overlapping) windows disagree;
* **ambiguous** – only isolated windows disagree (dense dialogue does this:
  a window's fit hardly changes with the offset there);
* **insufficient** – fewer than half of the windows could be measured, or a
  section has no measured window at all (no speech near it, or past the end
  of the media);
* **consistent** – every section has measured evidence and every measured
  window keeps its fit at the correction.

Two departures from the research rule, both conservative: two consecutive
disagreeing windows are reported as a mismatch even when fewer than half of
the windows could be measured (the research reported *insufficient* first),
and a section without any measured window is *insufficient* rather than
silently consistent (an unmeasured tail could hide an end cut). Measured
disagreement is never hidden by missing evidence elsewhere.

Silence alone is never a timing error: a window without speech near it has no
above-median fit and is "not measured", never "disagrees".
"""

from __future__ import annotations

from typing import Any

POLICY_VERSION = 1
MAX_RETAINED = 0.3
MIN_DEVIATION_SECONDS = 2.0
MIN_CONSECUTIVE = 2
MIN_MEASURED_SHARE = 0.5

STATUSES = {
    "consistent": "Locally consistent",
    "mismatch": "Potential localized mismatch",
    "ambiguous": "Ambiguous localized evidence",
    "insufficient": "Insufficient localized evidence",
    "not_evaluated": "Localized verification not performed",
}

# What may happen to a globally accepted audio candidate (review tiers).
ORDINARY = "ordinary"  # preview, download, confirmed replacement, batch approval
INDIVIDUAL = "individual"  # individual review and explicit acknowledgment; never in a batch
BLOCKED = "blocked"  # preview and download only

TIERS = {
    "consistent": ORDINARY,
    "ambiguous": INDIVIDUAL,
    "insufficient": INDIVIDUAL,
    "mismatch": BLOCKED,
    "not_evaluated": BLOCKED,
}

ACKNOWLEDGMENT = {
    "ambiguous": (
        "Localized synchronization could not be verified reliably: parts of the subtitle fit "
        "the speech almost equally well at other offsets (common in dense dialogue). I have "
        "reviewed this result individually and will check it in playback."
    ),
    "insufficient": (
        "Localized synchronization could not be verified: there was not enough speech under "
        "the subtitle to check its parts separately. Missing evidence is not a successful "
        "check. I have reviewed this result individually and will check it in playback."
    ),
}


def measured(window: dict[str, Any]) -> bool:
    return bool(window.get("usable")) and window.get("retained") is not None


def disagrees(window: dict[str, Any]) -> bool:
    return (
        measured(window)
        and float(window["retained"]) < MAX_RETAINED
        and abs(float(window.get("best_s") or 0.0)) >= MIN_DEVIATION_SECONDS
    )


def _not_evaluated(reason: str) -> dict[str, Any]:
    return {
        "policy": POLICY_VERSION,
        "status": "not_evaluated",
        "label": STATUSES["not_evaluated"],
        "summary": reason,
        "reasons": [reason],
        "sections": [],
    }


def _fmt_time(ms: int) -> str:
    seconds = max(0, int(ms)) // 1000
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}"


def _direction(seconds: float) -> str:
    return f"{abs(seconds):.1f} s {'later' if seconds > 0 else 'earlier'}"


def assess(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Classification of the analysis process's localized measurements (``evidence.localized``)."""
    if not raw:
        return _not_evaluated("Localized verification was not performed for this analysis")
    if raw.get("error"):
        return _not_evaluated("Localized verification failed; analyze the subtitle again")
    if raw.get("version") != 1:
        return _not_evaluated("Localized verification of an unknown version; analyze again")
    windows = list(raw.get("windows") or [])
    sections_raw = list(raw.get("sections") or [])
    flags = [disagrees(w) for w in windows]
    in_run = [False] * len(flags)
    start = 0
    for i in range(len(flags) + 1):
        if i == len(flags) or not flags[i]:
            if i - start >= MIN_CONSECUTIVE:
                in_run[start:i] = [True] * (i - start)
            start = i + 1
    count = sum(1 for w in windows if measured(w))

    step = max(1, int(raw.get("step_entries") or 1))
    sections = []
    unmeasured_sections = 0
    for number, sec in enumerate(sections_raw):
        first, last = int(sec["first"]), int(sec["last"])
        # A window covers a section when they share at least half a step of entries.
        covering = [
            i
            for i, w in enumerate(windows)
            if min(last, int(w["last"])) - max(first, int(w["first"])) + 1 >= (step + 1) // 2
        ]
        cover = [windows[i] for i in covering]
        if any(in_run[i] for i in covering):
            state = "mismatch"
        elif any(flags[i] for i in covering):
            state = "ambiguous"
        elif not any(measured(w) for w in cover):
            state = "insufficient"
        else:
            state = "consistent"
        if not any(measured(w) for w in cover):
            unmeasured_sections += 1
        # The deviation shown comes from the windows that decided the section's state.
        decisive = in_run if state == "mismatch" else flags
        worst = min(
            (windows[i] for i in covering if decisive[i]),
            key=lambda w: float(w["retained"]),
            default=None,
        )
        own = next((w for w in cover if int(w["first"]) == first), cover[0] if cover else {})
        deviation = None if worst is None else float(worst["best_s"])
        if state == "mismatch":
            reason = (
                "Overlapping windows fit the detected speech clearly better at another offset "
                "than at the correction"
            )
        elif state == "ambiguous":
            reason = (
                "One window fits better at another offset, but its neighbours agree with the "
                "correction"
            )
        elif state == "insufficient":
            reason = "Too little speech or subtitle time to check this part on its own"
        else:
            reason = "Agrees with the correction"
        sections.append(
            {
                "index": number + 1,
                "first_entry": first + 1,
                "last_entry": last + 1,
                "start_ms": int(sec["start_ms"]),
                "end_ms": int(sec["end_ms"]),
                "status": state,
                "label": STATUSES[state],
                "deviation_seconds": deviation,
                "subtitle_seconds": own.get("subtitle_seconds"),
                "speech_seconds": own.get("speech_seconds"),
                "reason": reason,
                "checkpoint_ms": int(sec["start_ms"])
                if state in ("mismatch", "ambiguous")
                else None,
            }
        )

    if any(in_run):
        status = "mismatch"
    elif (
        not windows
        or count < MIN_MEASURED_SHARE * len(windows)
        or not sections
        or unmeasured_sections
    ):
        status = "insufficient"
    elif any(flags):
        status = "ambiguous"
    else:
        status = "consistent"

    flagged = (
        [s for s in sections if s["status"] == status]
        if status in ("mismatch", "ambiguous")
        else []
    )
    if status == "mismatch":
        summary = f"Part of the subtitle may not follow the correction: {len(flagged)} section(s)"
        if flagged:
            first = flagged[0]
            fits = _direction(first["deviation_seconds"] or 0.0)
            summary += f", first at {_fmt_time(first['start_ms'])} (fits {fits})"
        summary += "."
    elif status == "ambiguous":
        summary = (
            f"{len(flagged)} section(s) could not be confirmed: isolated parts fit other offsets "
            "almost as well, which dense dialogue often causes."
        )
    elif status == "insufficient" and windows and count >= MIN_MEASURED_SHARE * len(windows):
        summary = (
            f"{unmeasured_sections} section(s) could not be checked: no detected speech near "
            "them, or they lie past the end of the media. Missing evidence is not a "
            "successful check."
        )
    elif status == "insufficient":
        summary = (
            f"Only {count} of {len(windows)} parts of the subtitle could be checked on their own."
        )
    else:
        summary = f"All {count} measured parts of the subtitle agree with the correction."
    return {
        "policy": POLICY_VERSION,
        "status": status,
        "label": STATUSES[status],
        "summary": summary,
        "reasons": [summary],
        "windows": len(windows),
        "measured": count,
        "disagreeing": sum(flags),
        "unmeasured_sections": unmeasured_sections,
        "sections": sections,
        "seconds": raw.get("seconds"),
        "rule": {
            "max_retained": MAX_RETAINED,
            "min_deviation_seconds": MIN_DEVIATION_SECONDS,
            "min_consecutive": MIN_CONSECUTIVE,
            "window_entries": raw.get("window_entries"),
            "search_seconds": raw.get("search_seconds"),
        },
    }


def current(method: str | None, stored: dict[str, Any] | None) -> dict[str, Any] | None:
    """The localized assessment of an analysis as the current policy sees it.

    ``None`` for reference-subtitle methods (the localized policy applies to
    audio only). Audio analyses recorded before v1.4.0, or under another
    policy version, are "not evaluated": they need a fresh analysis.
    """
    if method != "audio":
        return None
    if not stored:
        return _not_evaluated(
            "This analysis was made before localized verification (v1.4.0); analyze the "
            "subtitle again before replacing it"
        )
    if stored.get("policy") != POLICY_VERSION:
        return _not_evaluated(
            "This analysis was made under an earlier localized-verification policy; analyze again"
        )
    if stored.get("status") not in STATUSES:
        return _not_evaluated("The localized verification record is not recognized; analyze again")
    return stored


def tier(method: str | None, stored: dict[str, Any] | None) -> str:
    """Review tier of a globally accepted candidate."""
    local = current(method, stored)
    return ORDINARY if local is None else TIERS.get(local["status"], BLOCKED)


def blocked_reason(local: dict[str, Any]) -> str:
    if local["status"] == "mismatch":
        return (
            "Potential localized mismatch: part of the subtitle may need a different correction. "
            "Replacement is not offered for this result; inspect it in playback, try another "
            "reference or adjust it manually"
        )
    return local.get("summary") or STATUSES["not_evaluated"]
