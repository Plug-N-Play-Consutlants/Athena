"""Pure Scout session text serialization, shared by export and retention checks."""
from __future__ import annotations
import json


def render_session_text(payload):
    """Exact legacy/current Scout text serialization, derived from JSON turns."""
    turns = payload["turns"]
    lines = [
        "Scout Session Prompt/Response Log",
        "=================================",
        f"Created: {payload['created']}",
        f"Scout: {payload['version']}",
        "Note: Scout header is the export process; per-turn version is authoritative for historical requests.",
        f"Turns: {len(turns)}",
        "",
    ]
    for idx, turn in enumerate(turns, 1):
        answer = turn.get("answer", {}) if isinstance(turn, dict) else {}
        lines.extend([
            f"--- Turn {idx} ---",
            f"Time: {turn.get('timestamp', '')}",
            f"Mode: {turn.get('mode', '')}",
            f"Presentation: {turn.get('presentation_mode', 'normal')}",
            f"Prompt: {turn.get('question', '')}",
            "Request runtime: " + json.dumps(turn.get("runtime_provenance") or {"status": "legacy_turn_no_runtime_provenance"}, ensure_ascii=False, sort_keys=True),
            "USER-VISIBLE RESPONSE:",
            str(turn.get("user_visible_text") or "[Browser-rendered response was not captured for this turn.]"),
            "",
            "INTERNAL EXECUTION RESULT:",
            f"Title: {answer.get('title', '')}",
            f"Intent: {answer.get('intent', '')}",
            f"Confidence: {answer.get('confidence', '')}",
            "Internal response text:",
            str(answer.get("text") or answer.get("engine_conclusion") or ""),
        ])
        player_sections = [section for section in ((answer.get("athena_response") or {}).get("ui_sections") or [])
                           if isinstance(section, dict) and section.get("section_type") == "player_experience"]
        if player_sections:
            data = player_sections[0].get("data") or {}
            identity = data.get("identity") or {}
            lines.append("Player card:")
            for key in ("full_name", "team", "position", "age", "jersey_number", "photo_url", "assessment_badges"):
                lines.append(f"  {key}: {json.dumps(identity.get(key), ensure_ascii=False)}")
            for box in data.get("stat_boxes") or []:
                lines.append(f"  {box.get('label')}: {box.get('value')}")
        assessment = answer.get("professional_assessment")
        if isinstance(assessment, dict):
            lines.append("Professional assessment:")
            for key in ("current_tier", "career_legacy", "career_stage", "window_seasons", "trend", "recent_games", "recent_points", "source"):
                lines.append(f"  {key}: {json.dumps(assessment.get(key), ensure_ascii=False)}")
        facts = answer.get("observed_facts") or []
        if facts:
            lines.append("Observed facts:")
            lines.extend(f"  - {fact}" for fact in facts)
        for section, key in (("Primary evidence", "source_links"), ("Additional evidence", "more_source_links")):
            items=answer.get(key) or []
            if items:
                lines.append(section + ":")
                for item in items:
                    lines.append(f"  - {item.get('title') or item.get('label','')} | {item.get('publisher','')} | {item.get('published_at','')} | {item.get('url','')}")
                    if item.get('summary'): lines.append(f"    Summary: {item.get('summary')}")
        prompts=answer.get("suggested_prompts") or []
        if prompts:
            lines.append("Investigative follow-ups:")
            lines.extend(f"  - {item}" for item in prompts)
        limits = answer.get("known_limitations") or []
        if limits:
            lines.append("Known limitations:"); lines.extend(f"  - {item}" for item in limits)
        developer=answer.get("developer") or {}
        lifecycle=developer.get("request_lifecycle") if isinstance(developer,dict) else None
        if isinstance(lifecycle,dict):
            lines.append("Request lifecycle diagnostics:")
            lines.append(f"  stage: {lifecycle.get('stage')}")
            lines.append(f"  exception_type: {lifecycle.get('exception_type')}")
            lines.append(f"  missing_attribute: {lifecycle.get('missing_attribute')}")
            lines.append(f"  object_type: {lifecycle.get('object_type')}")
            for frame in lifecycle.get("frames") or []:
                lines.append(f"  at {frame.get('file')}:{frame.get('line')} in {frame.get('function')}")
        live=developer.get("live_evidence") if isinstance(developer,dict) else None
        if isinstance(live,dict):
            lines.append("Live evidence diagnostics:")
            for key in ("acquisition_escalation","feed_count","event_count","selected_count","discovery_match_count","corroborating_event_count","ignored_count","evidence_sufficiency"):
                lines.append(f"  {key}: {json.dumps(live.get(key), ensure_ascii=False)}")
            ignored=live.get("ignored_events") or []
            if ignored:
                lines.append("  Rejected evidence:")
                for item in ignored: lines.append(f"    - {item.get('title','')} | reasons={item.get('reasons',[])}")
        lines.append("")
    return "\n".join(lines)
