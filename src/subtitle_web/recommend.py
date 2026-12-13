"""Advisory recommended action per media item (default PT-BR workflow).

Built only from the effective subtitle coverage already stored for the item
and the stored OpenSubtitles search result. Nothing here performs an action,
starts a job, calls a provider or changes coverage semantics: it explains what
the user may choose to do next, in the documented priority order:

1. suitable external PT-BR exists → no action;
2. suitable embedded PT-BR exists → use the existing track (3. extraction is
   offered as an option when eligible);
4. generic Portuguese / specialized-only / partial / ambiguous / a subtitle whose
   verified text is not in its labelled language and nothing valid replaces it → review;
   (coverage not inspected or inspection failed → discover first: unknown is
   never treated as absent)
5. PT-BR absent and the provider is configured → search OpenSubtitles;
6. a suitable provider result exists → download it (or choose manually);
7. no suitable provider result and an English source exists → translate;
8. embedded English only → extract, then translate;
9. nothing usable → manual review;
10. timing adjustment is offered on the subtitle itself, on request.
"""

from __future__ import annotations

from typing import Any

from .engine.coverage import Action, Effective

PROVIDER_STATES = (
    "not_configured",
    "not_searched",
    "searching",
    "search_failed",
    "no_result",
    "ambiguous",
    "match",
    "expired",
)


def provider_state(search: dict[str, Any] | None, *, configured: bool, searching: bool) -> str:
    if not configured:
        return "not_configured"
    if searching:
        return "searching"
    if search is None:
        return "not_searched"
    if search.get("expired"):
        return "expired"
    return {
        "match": "match",
        "ambiguous": "ambiguous",
        "none": "no_result",
        "error": "search_failed",
    }.get(search.get("outcome") or "", "not_searched")


def _rec(code: str, priority: int, label: str, detail: str, **extra: Any) -> dict[str, Any]:
    return {"code": code, "priority": priority, "label": label, "detail": detail, **extra}


def recommend(
    item: dict[str, Any],
    search: dict[str, Any] | None = None,
    *,
    provider_configured: bool,
    searching: bool = False,
) -> dict[str, Any]:
    rec = _recommend(item, search, provider_configured=provider_configured, searching=searching)
    # A mismatched file is never hidden, even when another source keeps coverage intact.
    mismatches = (item.get("coverage") or {}).get("language_mismatches") or []
    if mismatches and item.get("coverage_status") != Effective.LANGUAGE_MISMATCH:
        names = ", ".join(m["file"] for m in mismatches[:3])
        rec["detail"] += f". Language mismatch in {names}: review it"
        rec["language_mismatch"] = True
    return rec


def _recommend(
    item: dict[str, Any],
    search: dict[str, Any] | None = None,
    *,
    provider_configured: bool,
    searching: bool = False,
) -> dict[str, Any]:
    status = item.get("coverage_status")
    action = item.get("coverage_action")
    reason = item.get("coverage_reason") or ""
    pstate = provider_state(search, configured=provider_configured, searching=searching)
    options: list[str] = []

    if status == Effective.PT_BR:
        if item.get("ptbr_external"):
            return _rec(
                "none",
                1,
                "No action needed",
                "A suitable external PT-BR subtitle exists",
                provider=pstate,
                options=options,
            )
        if action == Action.EXTRACT_PT_BR:
            options.append("extract_pt_br")
        return _rec(
            "use_embedded",
            2,
            "Use the embedded PT-BR track",
            "A suitable embedded PT-BR subtitle exists"
            + ("; extracting it to an external file is optional" if options else ""),
            provider=pstate,
            options=options,
        )
    if status in (
        Effective.PT_BR_PARTIAL,
        Effective.PT_BR_SPECIALIZED,
        Effective.GENERIC_PT,
        Effective.AMBIGUOUS,
        Effective.LANGUAGE_MISMATCH,
    ):
        if provider_configured:
            options.append("search_provider")
        return _rec(
            "review",
            4,
            "Review existing subtitles",
            reason or "Coverage needs review",
            provider=pstate,
            options=options,
        )
    if status == Effective.NOT_INSPECTED:
        return _rec(
            "discover",
            4,
            "Inspect embedded subtitles first",
            "Embedded subtitles were not inspected yet; PT-BR may already exist",
            provider=pstate,
            options=options,
        )
    if status == Effective.PROBE_FAILED:
        return _rec(
            "discover",
            4,
            "Retry the embedded subtitle inspection",
            "Inspection failed; whether PT-BR exists is unknown",
            provider=pstate,
            options=options,
        )

    # PT-BR coverage is confirmed absent from here on.
    fallback = {
        Effective.NEEDS_TRANSLATION: ("translate", 7, "Translate the English subtitle"),
        Effective.NEEDS_EXTRACTION: ("extract_en", 8, "Extract English, then translate"),
    }.get(status, ("manual", 9, "Manual review: no usable source"))
    if fallback[0] == "translate":
        options.append("translate")
    elif fallback[0] == "extract_en":
        options.append("extract_en")
    if pstate == "match":
        return _rec(
            "download",
            6,
            "Download the recommended subtitle",
            search.get("note") or "A suitable OpenSubtitles result was found",  # type: ignore[union-attr]
            provider=pstate,
            options=options,
        )
    if pstate == "ambiguous":
        return _rec(
            "choose_download",
            6,
            "Choose an OpenSubtitles result",
            "Compatible results exist but none is an exact match; choose manually",
            provider=pstate,
            options=options,
        )
    if pstate in ("not_searched", "expired"):
        return _rec(
            "search_provider",
            5,
            "Search OpenSubtitles",
            "PT-BR is missing; OpenSubtitles has not been searched"
            + (" recently" if pstate == "expired" else ""),
            provider=pstate,
            options=options,
        )
    if pstate == "searching":
        return _rec(
            "wait_search",
            5,
            "Search in progress",
            "An OpenSubtitles search is running",
            provider=pstate,
            options=options,
        )
    if pstate == "search_failed":
        return _rec(
            "search_provider",
            5,
            "Retry the OpenSubtitles search",
            "The last search failed; that does not mean no subtitles exist",
            provider=pstate,
            options=options,
        )
    # Provider not configured, or searched with no suitable result.
    code, priority, label = fallback
    detail = {
        "translate": "An eligible English subtitle exists",
        "extract_en": "Only an embedded English subtitle is available",
        "manual": "No PT-BR and no eligible English source",
    }[code]
    if pstate == "no_result":
        detail = "No suitable OpenSubtitles result. " + detail
    return _rec(code, priority, label, detail, provider=pstate, options=options)
