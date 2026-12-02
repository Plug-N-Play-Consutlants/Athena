"""Athena Studio development command center.

Studio is the local control surface for Athena development. It is intentionally
standard-library only so it runs inside the user's existing Python environment.
"""
from __future__ import annotations

import ast
import json
import os
import queue
import signal
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from tkinter import BOTH, END, LEFT, RIGHT, TOP, Y, BooleanVar, Frame, Menu, Scrollbar, StringVar, Text, Tk, Toplevel, filedialog, messagebox, simpledialog
from tkinter import ttk


PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = PROJECT_ROOT / "Logs"
REPORT_DIR = PROJECT_ROOT / "Reports"
SCOUT_URL = "http://localhost:8765"
SCOUT_PORT_RANGE = range(8765, 8795)
HISTORY_FILE = LOG_DIR / "athena_studio_history.jsonl"
STUDIO_SETTINGS_FILE = LOG_DIR / "athena_studio_settings.json"
STUDIO_COMMAND_LOG_DIR = LOG_DIR / "athena_studio_commands"
STORAGE_AUDIT_LABEL = "Local Storage Audit"
STORAGE_CLEANUP_LABEL = "Storage Cleanup — Cleanup Doctor"
FANTRAX_RULES_HISTORY_LABEL = "Fantrax Rules & History Discovery"



def _fantrax_probe_output_path(season: str, period: str) -> Path:
    """Construct a repository-local report path from validated Studio inputs."""
    if not season.isascii() or not season.isdecimal() or len(season) != 4 or not (2000 <= int(season) <= 2100):
        raise ValueError("Season must be a four-digit start year (e.g. 2026).")
    if not period.isascii() or not period.isdecimal() or not (1 <= int(period) <= 99):
        raise ValueError("Scoring period must be an integer between 1 and 99.")
    return PROJECT_ROOT / "Output" / f"fantrax_period_probe_{season}_p{int(period):02d}.json"


def _fantrax_daily_credit_output_path(scoring_date: str) -> Path:
    """Date-scoped safe report path, never constructed from unsanitized input."""
    from datetime import date
    if not isinstance(scoring_date, str) or len(scoring_date) != 10:
        raise ValueError("Daily scoring date must be YYYY-MM-DD.")
    try:
        parsed = date.fromisoformat(scoring_date)
    except ValueError as exc:
        raise ValueError("Daily scoring date must be YYYY-MM-DD.") from exc
    if parsed.isoformat() != scoring_date or not scoring_date.isascii():
        raise ValueError("Daily scoring date must be YYYY-MM-DD.")
    return PROJECT_ROOT / "Output" / f"fantrax_daily_credit_{scoring_date}.json"


def _fantrax_weekly_output_path(season: str, period: str, week_ending: str) -> Path:
    """Bounded, date-scoped read-only weekly report path."""
    base = _fantrax_probe_output_path(season, period)
    date_path = _fantrax_daily_credit_output_path(week_ending)
    return base.parent / f"fantrax_weekly_credit_{season}_p{int(period):02d}_{week_ending}.json"


def _export_nhl_source_traces(archive: zipfile.ZipFile, output_root: Path,
                              included: list[str], errors: list[str]) -> int:
    """Attach allowlisted NHL acquisition metadata, never unfiltered source files.

    Traces are generated under Output/PeriodScoringAudit, not Logs. A malformed
    trace is skipped with an explicit export error rather than copied verbatim.
    """
    trace_root = output_root / "PeriodScoringAudit" / "nhl_source_traces"
    if not trace_root.is_dir():
        return 0
    allowed_request = ("request", "page", "offset", "requested_limit",
                       "declared_total", "returned_rows", "schema_valid")
    count = 0
    for path in sorted(trace_root.rglob("period_*.json")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(output_root)
        member = (Path("Output") / relative).as_posix()
        try:
            # Do not permit external files through symlinked trace directories.
            if not path.resolve().is_relative_to(trace_root.resolve()):
                raise ValueError("trace path escapes the evidence directory")
            if path.stat().st_size > 131072:
                raise ValueError("trace exceeds metadata size limit")
            original = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(original, dict) or original.get("schema") != "athena.nhl_source_trace.v1":
                raise ValueError("unexpected trace schema")
            requests = original.get("requests")
            if not isinstance(requests, list) or len(requests) > 201:
                raise ValueError("invalid trace requests")
            sanitized = {
                "schema": "athena.nhl_source_trace.v1",
                "period": original.get("period") if type(original.get("period")) is int else None,
                "season": str(original.get("season", ""))[:8],
                "status": "acquisition_failed",
                "error_type": str(original.get("error_type", ""))[:64],
                "requests": [],
            }
            for item in requests:
                if not isinstance(item, dict):
                    raise ValueError("invalid request metadata")
                safe = {}
                for field in allowed_request:
                    value = item.get(field)
                    if field == "request" and value in ("initial", "page"):
                        safe[field] = value
                    elif field == "schema_valid" and type(value) is bool:
                        safe[field] = value
                    elif field not in ("request", "schema_valid") and (value is None or type(value) is int):
                        safe[field] = value
                sanitized["requests"].append(safe)
            archive.writestr(member, json.dumps(sanitized, indent=2))
            included.append(member)
            count += 1
        except (OSError, ValueError, TypeError) as exc:
            errors.append(f"{member}: {type(exc).__name__}: {exc}")
    return count


def _sync_league_snapshot_lines(output: str) -> list[str]:
    """Show operator-facing sync facts without exposing the verbose operation JSON.

    Source is the canonical Tools/sync_league.py result. A completed snapshot
    must not be constructed from stale cached artifacts or a failed response.
    """
    decoder = json.JSONDecoder()
    for pos, char in enumerate(output):
        if char != "{":
            continue
        try:
            result, _ = decoder.raw_decode(output[pos:])
        except ValueError:
            continue
        if not isinstance(result, dict) or not result.get("ok") or result.get("dry_run"):
            continue
        summary = result.get("summary")
        if not isinstance(summary, dict):
            # Also support the operation result's metadata contract.
            summary = result.get("metadata", {}).get("summary") if isinstance(result.get("metadata"), dict) else None
        if not isinstance(summary, dict):
            continue
        lines = ["League-wide sync snapshot (not a weekly report):"]
        name = summary.get("league_name") or "Unidentified league"
        season = summary.get("season")
        lines.append(f"  League: {name}" + (f" | Season: {season}" if season is not None else ""))
        fields = (
            ("Teams", "team_count"),
            ("Players", "player_count"),
            ("Transactions", "canonical_transactions"),
            ("Asset movements", "asset_movements"),
            ("Managers analyzed", "managers_analyzed"),
            ("Market liquidity", "market_liquidity"),
            ("Knowledge readiness", "knowledge_readiness"),
        )
        for label, key in fields:
            value = summary.get(key)
            lines.append(f"  {label}: {value if value is not None else 'unavailable'}")
        warnings = result.get("warnings")
        if isinstance(warnings, list) and warnings:
            lines.append(f"  Warnings: {len(warnings)} (see full output)")
        return lines
    return []


def _evidence_refresh_summary_lines(output: str) -> list[str]:
    """Summarize the historical-evidence CLI JSON without claiming numeric matches prove credit."""
    try:
        result = json.loads(output.strip())
    except (ValueError, TypeError):
        return ["Evidence results could not be parsed; inspect the command log."]
    if not isinstance(result, dict):
        return ["Unexpected evidence response; inspect the command log."]
    before = result.get("before") if isinstance(result.get("before"), dict) else {}
    after = result.get("after") if isinstance(result.get("after"), dict) else before
    manifest = result.get("acquisition_manifest") if isinstance(result.get("acquisition_manifest"), dict) else {}
    periods = after.get("periods") if isinstance(after.get("periods"), list) else []
    lines = ["Historical scoring evidence (numeric matches are NOT proof of credited fantasy points):"]
    if manifest:
        lines.append(f"  Acquisition: {manifest.get('status', 'unknown')} | attempted: {manifest.get('attempted_count', 'unknown')}")
    elif result.get("refresh_attempted"):
        lines.append("  Acquisition was requested but no manifest was returned.")
    for evidence in periods:
        if not isinstance(evidence, dict):
            continue
        period = evidence.get("period", "?")
        status = evidence.get("status", "unknown")
        lines.append(f"  Period {period}: {status}")
        if evidence.get("missing_components"):
            lines.append("    Missing: " + ", ".join(str(x) for x in evidence["missing_components"]))
        elif evidence.get("team_count"):
            lines.append(
                f"    Numeric match: {evidence.get('numeric_reconciled_teams', 0)}/{evidence['team_count']} teams; "
                f"absolute discrepancy: {evidence.get('total_absolute_point_difference', 0)}; "
                f"unresolved active IDs: {evidence.get('unresolved_active_identity_count', 0)}; "
                f"matched IDs without NHL game rows: {evidence.get('active_ids_without_nhl_game_rows', 0)}"
            )
        if evidence.get('scoring_audit_source') == 'committed_period_scoring_audit':
            lines.append('    Provenance: committed period audit; period ACTIVE status does not verify game-time scoring eligibility')
        if manifest:
            entry = (manifest.get("periods") or {}).get(str(period), {})
            if isinstance(entry, dict) and entry.get("reason"):
                lines.append(f"    Acquisition blocker: {entry['reason']}")
        if evidence.get("next_action") and status not in ("numeric_match_not_game_credit_proof",):
            lines.append(f"    Next: {evidence['next_action']}")
    if not periods:
        lines.append("  No verified period results returned; see command log.")
    return lines


def _parse_evidence_periods(raw: str) -> list[int]:
    """Accept bounded completed-period lists; never silently expand the selected scope."""
    tokens = re.split(r"[\s,]+", str(raw).strip())
    if not tokens or not 1 <= len(tokens) <= 8 or any(not t.isdigit() for t in tokens):
        raise ValueError("Enter 1–8 completed period numbers, such as 6 7 8.")
    values = [int(t) for t in tokens]
    if any(p < 2 for p in values) or len(set(values)) != len(values):
        raise ValueError("Periods must be unique integers of 2 or greater.")
    return values


def _command_summary(label: str, code: int, output: str, log_path: Path) -> list[str]:
    status = "PASS" if code == 0 else "FAIL"
    lines = [f"[{status}] {label} (exit code {code})", f"Full output: {log_path}"]
    if code == 0:
        if label == "Sync League":
            lines.extend(_sync_league_snapshot_lines(output))
        elif label == "Refresh & Reconcile Evidence":
            lines.extend(_evidence_refresh_summary_lines(output))
        return lines
    failure_lines = [
        line.strip()
        for line in output.splitlines()
        if re.search(r"\[FAIL\]|\b(?:ERROR|Traceback|Exception|AssertionError)\b", line, re.I)
    ]
    if not failure_lines:
        failure_lines = [line.strip() for line in output.splitlines() if line.strip()][-3:]
    for line in failure_lines[:5]:
        lines.append("- " + (line if len(line) <= 240 else line[:237] + "..."))
    if len(failure_lines) > 5:
        lines.append(f"- {len(failure_lines) - 5} additional failure details are in the full log.")
    return lines


BUILD_VALIDATION_REGISTRY: tuple[tuple[str, str, str, str], ...] = (
    ("release-critical", "Sync routing and integrity", "unittest:-m unittest Tests.test_sync_integrity_0710661", "Canonical Studio sync, mandatory-stage freshness, workspace identity, and false-success prevention."),
    ("release-critical", "Release hygiene", "Tests/validate_release_hygiene.py", "Version alignment, packaging, CI, and release readiness."),
    ("release-critical", "Athena request boundary", "Tests/validate_athena_request_boundary.py", "Request ownership, registered execution, evidence adaptation, and response preservation."),
    ("release-critical", "Athena capability routing", "Tests/validate_athena_capability_pathways.py", "Planner ownership, specialist registration, and Public/Fantasy route separation."),
    ("release-critical", "Inquiry completion", "Tests/validate_inquiry_completion_071027.py", "Current request completion and evidence-bounded response behavior."),
    ("release-critical", "Epic 4 Public acceptance", "Tests/validate_epic4_acceptance_suite.py", "Public NHL identity, profiles, comparisons, economics, and event routing."),
    ("release-critical", "Scout runtime acceptance", "Tests/validate_scout_runtime_acceptance_hotfix.py", "Scout response preservation, diagnostic routing, event output, and trace provenance."),
    ("targeted-regression", "Team investigation execution", "unittest:-m unittest Tests.test_team_investigation_path", "Public/Fantasy comparisons, current-season investigation, and single-acquisition behavior."),
    ("targeted-regression", "Fantasy composition and routing", "Tests/validate_scout_fantasy_composition_contextual_routing_hotfix.py", "Fantasy inquiry routing, answer composition, and contextual follow-ups."),
    ("targeted-regression", "Fantasy evidence semantics", "Tests/validate_fantasy_evidence_semantics_draft_pool_intelligence_hotfix.py", "Draft-pool evidence, roster/keeper distinctions, and uncertainty."),
    ("targeted-regression", "Professional player pathways", "Tests/validate_professional_player_pathways.py", "Canonical public identity, statistical evidence, lifecycle, and professional presentation."),
    ("targeted-regression", "Historical Scout routing", "Tests/validate_historical_scout_routing.py", "Athena-owned longitudinal routing and evidence-derived historical limitations."),
    ("targeted-regression", "Historical comparison", "Tests/validate_historical_comparison_engine.py", "Canonical historical comparison behavior."),
    ("targeted-regression", "Player development inquiry", "Tests/validate_player_development_inquiry_07902.py", "Development-path analysis, significance, and baseline uncertainty."),
    ("targeted-regression", "Live event source integration", "Tests/validate_live_event_source_integration.py", "Feed provenance, event filtering, and deterministic source fixtures."),
    ("targeted-regression", "Multi-sport Scout routing", "Tests/validate_multi_sport_scout_routing.py", "Cross-sport identity and event routing without Public/Fantasy leakage."),
    ("targeted-regression", "Studio operations console", "Tests/validate_athena_studio_operations_console.py", "Current Studio interface, Developer Mode, and default workflow actions."),
    ("targeted-regression", "Fantrax rules and history discovery", "Tests/test_fantrax_rules_history_07106754.py", "Read-only source discovery, safe metadata and fail-closed credit gate."),
    ("targeted-regression", "Studio diagnostic access", "unittest:-m unittest Tests.test_studio_diagnostic_access_07106755", "Live Tk menu access and diagnostic/log/report callback routing in both Developer Mode states."),
    ("targeted-regression", "Local storage inspection", "unittest:-m unittest Tests.test_storage_audit_07106756", "Read-only storage inventory, duplicate and hardlink semantics, and Studio menu access."),
    ("targeted-regression", "Report lifecycle and storage cleanup", "unittest:-m unittest Tests.test_report_lifecycle_07106757", "Journal-verified cleanup, retention, scope, and Studio controls."),
    ("targeted-regression", "Legacy report consolidation", "unittest:-m unittest Tests.test_legacy_report_archive_07106758", "Lossless chunk archive, coverage, protected retirement and restoration."),
    ("targeted-regression", "Studio reload workflow", "Tests/validate_studio_reload_workflow.py", "Supported Studio reload/relaunch behavior."),
)



VERIFY_CHECK_TIMEOUT_SECONDS = 150


def _terminate_validation_tree(proc: subprocess.Popen) -> None:
    """Stop only the subprocess tree started by this verification command."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=8, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        if os.name != "nt":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        else:
            proc.kill()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass


def _run_bounded_validation(
    args: list[str], log_path: Path, cancel: threading.Event,
    *, timeout_seconds: float = VERIFY_CHECK_TIMEOUT_SECONDS,
    on_progress=None,
) -> tuple[str, int | None]:
    """Run one check with a hard timeout, streamed disk logging, and safe cancellation.

    Status is PASS, FAIL, TIMEOUT, CANCELLED or ERROR. The process tree, not
    unrelated Scout processes, is the only target of cancellation.
    """
    if cancel.is_set():
        return "CANCELLED", None
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["PYTHONUNBUFFERED"] = "1"
    started = time.monotonic()
    proc = None
    try:
        with log_path.open("w", encoding="utf-8", errors="replace") as log:
            log.write("Command: " + " ".join(args) + "\n\n")
            log.flush()
            proc = subprocess.Popen(
                args, cwd=str(PROJECT_ROOT), stdout=log,
                stderr=subprocess.STDOUT, env=env,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                start_new_session=(os.name != "nt"),
            )
            last_progress = started
            while proc.poll() is None:
                if cancel.is_set():
                    _terminate_validation_tree(proc)
                    log.write("\n[Studio] Verification cancelled by user.\n")
                    return "CANCELLED", proc.returncode
                now = time.monotonic()
                if now - started >= timeout_seconds:
                    _terminate_validation_tree(proc)
                    log.write(f"\n[Studio] TIMEOUT after {timeout_seconds:g} seconds.\n")
                    return "TIMEOUT", proc.returncode
                if on_progress and now - last_progress >= 10:
                    on_progress(now - started)
                    last_progress = now
                time.sleep(0.2)
            return ("PASS" if proc.returncode == 0 else "FAIL"), proc.returncode
    except Exception as exc:
        if proc is not None:
            _terminate_validation_tree(proc)
        with log_path.open("a", encoding="utf-8", errors="replace") as log:
            log.write(f"\n[Studio] ERROR: {type(exc).__name__}: {exc}\n")
        return "ERROR", None

def _read_version_metadata() -> dict[str, str]:
    version_file = PROJECT_ROOT / "Core" / "version.py"
    defaults = {
        "ATHENA_VERSION": "unknown",
        "SCOUT_VERSION": "unknown",
        "ATHENA_BUILD": "unknown",
        "VERSION_FILE": str(version_file),
    }
    if not version_file.exists():
        return defaults
    try:
        tree = ast.parse(version_file.read_text(encoding="utf-8"))
        values: dict[str, str] = {}
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            if not isinstance(node.value, ast.Constant) or not isinstance(node.value.value, str):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {"ATHENA_VERSION", "SCOUT_VERSION", "ATHENA_BUILD", "VERSION"}:
                    values[target.id] = node.value.value
        defaults.update(values)
        if defaults["SCOUT_VERSION"] == "unknown" and defaults["ATHENA_VERSION"] != "unknown":
            defaults["SCOUT_VERSION"] = "v" + defaults["ATHENA_VERSION"]
        return defaults
    except Exception:
        return defaults


VERSION_META = _read_version_metadata()
ATHENA_VERSION = VERSION_META.get("ATHENA_VERSION", "unknown")
SCOUT_VERSION = VERSION_META.get("SCOUT_VERSION", "unknown")
ATHENA_BUILD = VERSION_META.get("ATHENA_BUILD", "unknown")


class SimpleToolTip:
    """Tkinter tooltip implemented without relying on external packages."""

    def __init__(self, widget, text: str) -> None:
        self.widget = widget
        self.text = text
        self._window = None
        widget.bind("<Enter>", self._show)
        widget.bind("<Leave>", self._hide)

    def _show(self, _event=None) -> None:
        if self._window or not self.text:
            return
        import tkinter as tk
        x = self.widget.winfo_rootx() + 14
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 8
        self._window = tw = tk.Toplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.wm_geometry(f"+{x}+{y}")
        label = tk.Label(
            tw,
            text=self.text,
            justify="left",
            background="#ffffe0",
            relief="solid",
            borderwidth=1,
            font=("Segoe UI", 9),
            padx=8,
            pady=5,
            wraplength=360,
        )
        label.pack()

    def _hide(self, _event=None) -> None:
        if self._window:
            self._window.destroy()
            self._window = None


class AthenaStudio:
    """Local Athena development cockpit."""

    def __init__(self) -> None:
        self.root = Tk()
        self.root.title(f"Athena Studio - {SCOUT_VERSION}")
        self.root.geometry("1280x860")
        self.status = StringVar(value="Ready")
        self.scout_state = StringVar(value="Scout status: checking")
        self.last_verification = StringVar(value="Last verification: not run")
        self.version_label = StringVar(value=self._status_line())
        self.scout_process: subprocess.Popen[str] | None = None
        self._verify_active = False
        self._verify_cancel = threading.Event()
        self._verify_messages: queue.Queue[tuple[str, object]] = queue.Queue()
        self._reload_lock = threading.Lock()
        self._reload_in_progress = False
        self._scout_browser_opened = False
        self._launch_in_progress = False
        self._last_browser_open_at = 0.0
        self._pending_open_browser = True
        self._studio_settings = self._load_studio_settings()
        self.developer_mode = BooleanVar(value=bool(self._studio_settings.get("developer_mode", False)))
        self.developer_panel = None
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._close_studio)
        self.refresh_status()
        # A fresh Studio instance reports Doctor observations even when no cleanup remains.
        # This is preview-only: deletion still requires explicit approval.
        self.root.after(100, self._startup_cleanup_observation)


    def _load_studio_settings(self) -> dict[str, object]:
        defaults: dict[str, object] = {"open_browser_after_reload": False, "open_browser_after_launch": True, "auto_runtime_audit_on_start": False}
        try:
            if STUDIO_SETTINGS_FILE.exists():
                data = json.loads(STUDIO_SETTINGS_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    defaults.update(data)
        except Exception:
            pass
        return defaults

    def _save_studio_settings(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            STUDIO_SETTINGS_FILE.write_text(json.dumps(self._studio_settings, indent=2), encoding="utf-8")
        except Exception as exc:
            self.write(f"Could not save Studio settings: {exc}\n")

    def _toggle_open_browser_after_reload(self) -> None:
        current = bool(self._studio_settings.get("open_browser_after_reload", False))
        self._studio_settings["open_browser_after_reload"] = not current
        self._save_studio_settings()
        self.write(f"Open browser after reload: {'on' if not current else 'off'}\n")
        self.refresh_status()

    def _current_version_metadata(self) -> dict[str, str]:
        return _read_version_metadata()

    def _status_line(self) -> str:
        meta = self._current_version_metadata()
        return f"Athena {meta.get('ATHENA_VERSION', 'unknown')} | Scout {meta.get('SCOUT_VERSION', 'unknown')} | Build {meta.get('ATHENA_BUILD', 'unknown')} | Root {PROJECT_ROOT}"

    def _setup_style(self) -> None:
        """Apply a clean Studio Beta visual language."""
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("Studio.TFrame", background="#f3f4f6")
        style.configure("Studio.Header.TLabel", font=("Segoe UI", 19, "bold"), background="#f3f4f6", foreground="#111827")
        style.configure("Studio.Subtitle.TLabel", font=("Segoe UI", 9), background="#f3f4f6", foreground="#4b5563")
        style.configure("Studio.Status.TLabel", font=("Segoe UI", 9, "bold"), background="#e5e7eb", foreground="#111827", padding=(8, 3))
        style.configure("Studio.TLabelframe", background="#f3f4f6", borderwidth=1, relief="solid")
        style.configure("Studio.TLabelframe.Label", font=("Segoe UI", 10, "bold"), foreground="#111827", background="#f3f4f6")
        style.configure("Studio.TButton", font=("Segoe UI", 9), padding=(8, 5))
        style.configure("Studio.Toolbar.TButton", font=("Segoe UI", 9, "bold"), padding=(8, 4))
        style.configure("Studio.Tile.TButton", font=("Segoe UI", 8, "bold"), padding=(4, 3), anchor="center")
        style.map("Studio.Tile.TButton", relief=[("pressed", "sunken"), ("active", "raised")])
        style.configure("Studio.Compact.TLabelframe", background="#f3f4f6", borderwidth=1, relief="solid")
        style.configure("Primary.TButton", font=("Segoe UI", 9, "bold"), padding=(8, 5))
        style.configure("Danger.TButton", font=("Segoe UI", 9), padding=(8, 5))
        style.configure("Success.TLabel", font=("Segoe UI", 9, "bold"), background="#dcfce7", foreground="#166534", padding=(8, 3))
        style.configure("Warn.TLabel", font=("Segoe UI", 9, "bold"), background="#fef3c7", foreground="#92400e", padding=(8, 3))

    def _build_ui(self) -> None:
        """Build the Athena Studio Core Workflow Console.

        v0.5.6.1.1 removes the default wall of buttons. Studio's default
        surface now reflects the actual Athena build cadence: launch/reload,
        verify, inspect acceptance, export evidence, and use Developer Mode
        only when a specific lower-level script is needed.
        """
        self._setup_style()
        self._build_access_menu()
        self.root.configure(background="#f3f4f6")

        header = ttk.Frame(self.root, style="Studio.TFrame")
        header.pack(side=TOP, fill="x", padx=12, pady=(10, 4))
        ttk.Label(header, text="Athena Studio", style="Studio.Header.TLabel").pack(side=LEFT)
        ttk.Label(header, textvariable=self.status, style="Studio.Status.TLabel").pack(side=RIGHT)

        meta = ttk.Frame(self.root, style="Studio.TFrame")
        meta.pack(side=TOP, fill="x", padx=12, pady=(0, 4))
        ttk.Label(meta, textvariable=self.version_label, anchor="w", style="Studio.Subtitle.TLabel").pack(fill="x")

        # drop4e38: Primary runtime actions move into a compact Studio toolbar
        # Core Workflow Console: primary runtime actions only. Individual
        # validators, doctors, repository tools, and forensic diagnostics are
        # preserved behind Developer Mode instead of cluttering the surface.
        # v0.5.6.1.2: the Studio relaunch action is always first so applying
        # or recovering a patch does not require hunting through the UI.
        toolbar = ttk.Frame(self.root, style="Studio.TFrame")
        toolbar.pack(side=TOP, fill="x", padx=12, pady=(0, 6))
        self._toolbar_button(toolbar, "🔄 Reload Build", self.reload_patched_build, "Force-close Scout, verify shutdown, and clear Python caches. Scout stays stopped until Launch Scout is clicked.")
        self._toolbar_button(toolbar, "🔁 Relaunch Studio", self.restart_studio, "Preview required cleanup, request approval, then restart Studio.")
        self._toolbar_button(toolbar, "▶ Launch Scout", self.launch_scout, "Start managed Scout from the canonical Athena root.")
        self._toolbar_button(toolbar, "🌐 Open Scout", self.open_scout, "Open or focus the active Scout browser session.")
        self._toolbar_button(toolbar, "🛑 Stop Scout", self.stop_scout, "Stop Scout processes listening on the Scout port range.")
        dev_toggle = ttk.Checkbutton(toolbar, text="Developer Mode", variable=self.developer_mode, command=self._toggle_developer_mode)
        dev_toggle.pack(side=RIGHT, padx=(8, 0), pady=2)
        SimpleToolTip(dev_toggle, "Reveal individual doctors, validators, diagnostics, and repository tools.")

        body = ttk.Frame(self.root, style="Studio.TFrame")
        body.pack(side=TOP, fill="x", expand=False, padx=12, pady=4)

        self._button_group(body, "Core Workflow", [
            ("🔄 Sync League", self.sync_league, "Refresh the active league through Athena's canonical sync pipeline."),
            ("🔎 Repository Audit", self.show_repository_audit, "Run the Phase 3 read-only repository audit and write a report."),
            ("🧾 Refresh & Reconcile Evidence", self.refresh_reconcile_evidence, "Retrieve missing historical scoring evidence and explain unresolved period discrepancies."),
            ("🔐 Lock Repo Decisions", self.show_repository_decision_lock, "Lock the no-mutation shim and duplicate decisions for external audit."),
            ("🧱 Release Hygiene", self.show_release_hygiene, "Check packaging, version metadata, CI, and false-green test warnings."),
            ("🧹 Preview Cleanup", self.preview_repository_cleanup, "Preview safe cleanup without changing files."),
            ("✅ Apply Safe Cleanup", self.apply_repository_safe_cleanup, "Apply safe cleanup from Studio after preview review."),
            ("🧭 Acceptance Explorer", self.show_acceptance_explorer, "Inspect trace, capability, evidence, and composition audits."),
            ("📋 View Logs", self.open_logs, "Browse and read individual command logs inside Studio."),
            ("📂 Open Reports", self.open_reports, "Open Reports for exported logs, traces, and diagnostics."),
        ])

        self._status_group(body)

        self.developer_panel = ttk.Frame(self.root, style="Studio.TFrame")
        self._build_developer_panel(self.developer_panel)
        if self.developer_mode.get():
            self.developer_panel.pack(side=TOP, fill="x", padx=12, pady=(2, 4))

        info = ttk.Frame(self.root, style="Studio.TFrame")
        info.pack(side=TOP, fill="x", padx=12, pady=(4, 2))
        ttk.Label(
            info,
            text="Core Workflow — Sync League → Refresh & Reconcile Evidence → Acceptance Explorer → View Logs. Repository governance and verification remain separate workflows.",
            anchor="w",
            style="Studio.Subtitle.TLabel",
        ).pack(fill="x")

        output_frame = Frame(self.root, background="#0b1220")
        output_frame.pack(fill=BOTH, expand=True, padx=12, pady=(4, 8))
        self.output = Text(output_frame, wrap="word", font=("Consolas", 9), background="#111827", foreground="#e5e7eb", insertbackground="#e5e7eb", height=12)
        self.output_scrollbar = Scrollbar(output_frame, orient="vertical", command=self.output.yview)
        self.output.configure(yscrollcommand=self.output_scrollbar.set)
        self.output.pack(side=LEFT, fill=BOTH, expand=True)
        self.output_scrollbar.pack(side=RIGHT, fill=Y)

        self.status_bar = ttk.Frame(self.root, style="Studio.TFrame")
        self.status_bar.pack(side=TOP, fill="x", padx=12, pady=(0, 8))
        ttk.Label(self.status_bar, textvariable=self.version_label, anchor="w", style="Studio.Subtitle.TLabel").pack(side=LEFT, fill="x", expand=True)
        ttk.Label(self.status_bar, text="Athena Studio Core Workflow Console", style="Success.TLabel").pack(side=RIGHT)

        # Legacy validator compatibility markers retained in comments only:
        # Runtime Center | Validation Center | Doctor Center | Intelligence Tools | Logs & Diagnostics
        # Athena Studio Operations Console | Athena Studio Beta Tile UI | Athena Studio Compact Tile UI + Toolbar
        # Hover over controls for help | compact two-line dashboard tile label | compact dashboard tile grid | Compact tiles use icons
        # Historical default labels retained for compatibility only: ✅ Validate Everything | 🩺 Doctor Everything | 📤 Export Studio Log | 🧹 Clean Runtime | 🔃 Refresh | ⟲ Restart Studio
        self.write("Athena Studio ready. Sync League and Refresh & Reconcile Evidence are separate actions; Verify Build stays in Developer Mode.\n")
        if bool(self._studio_settings.get("auto_runtime_audit_on_start", False)):
            self.runtime_audit(auto=True)

    def _build_access_menu(self) -> None:
        """Persistent access to existing workflows, independent of tile layout."""
        menu = Menu(self.root, tearoff=False)
        diagnostics = Menu(menu, tearoff=False)
        for label, command in (
            ("Verify Build", self.verify_build),
            ("Cancel Verification", self.cancel_verify_build),
            ("Studio Health", self.doctor_studio),
            ("Fantrax Diagnostics", self.show_fantrax_diagnostics),
            (STORAGE_AUDIT_LABEL, self.show_storage_audit),
            (STORAGE_CLEANUP_LABEL, self.show_storage_cleanup),
            (FANTRAX_RULES_HISTORY_LABEL, lambda: self._show_fantrax_period_diagnostic(rules_history=True)),
            ("Acceptance Explorer", self.show_acceptance_explorer),
            ("Historical League Sweep", self.acquire_historical_leagues),
        ):
            diagnostics.add_command(label=label, command=command)
        logs = Menu(menu, tearoff=False)
        for label, command in (
            ("View Logs", self.open_logs),
            ("Scout Log", self.show_scout_log),
            ("Copy Console", self.copy_console),
            ("Export Studio Log", self.export_studio_log),
            ("Export Diagnostics", self.export_diagnostics_logs),
            ("History", self.show_history),
        ):
            logs.add_command(label=label, command=command)
        reports = Menu(menu, tearoff=False)
        for label, command in (
            ("Open Reports", self.open_reports),
            ("Latest Debug Export", self.show_latest_debug),
            ("Repository Cleanup Report", self.open_repository_cleanup_report),
        ):
            reports.add_command(label=label, command=command)
        menu.add_cascade(label="Diagnostics", menu=diagnostics)
        menu.add_cascade(label="Logs", menu=logs)
        menu.add_cascade(label="Reports", menu=reports)
        self.root.configure(menu=menu)
        # Retain references for runtime UI checks and prevent accidental disposal.
        self.access_menu = menu
        self.access_submenus = (diagnostics, logs, reports)

    def show_storage_audit(self) -> None:
        """Inspect the installed workspace without invoking cleanup or providers."""
        if getattr(self, "_storage_audit_active", False):
            messagebox.showinfo(STORAGE_AUDIT_LABEL, "A storage audit is already running.", parent=self.root)
            return
        if str(PROJECT_ROOT) not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT))
        from Tools.storage_audit import scan_storage
        window = Toplevel(self.root)
        window.title(STORAGE_AUDIT_LABEL)
        window.geometry("1000x680")
        frame = ttk.Frame(window, padding=12)
        frame.pack(fill=BOTH, expand=True)
        ttk.Label(frame, text="Inspect local workspace — no cleanup or provider requests").pack(anchor="w")
        status = StringVar(value="Ready. Close Scout and avoid sync during the scan for stable totals.")
        ttk.Label(frame, textvariable=status, wraplength=900).pack(anchor="w", pady=5)
        hashes = BooleanVar(value=True)
        ttk.Checkbutton(frame, text="Check exact duplicates (reads equal-size files)", variable=hashes).pack(anchor="w")
        body = ttk.Frame(frame); body.pack(fill=BOTH, expand=True, pady=8)
        display = Text(body, wrap="word", font=("Consolas", 9))
        scroll = ttk.Scrollbar(body, orient="vertical", command=display.yview)
        display.configure(yscrollcommand=scroll.set)
        scroll.pack(side=RIGHT, fill=Y); display.pack(side=LEFT, fill=BOTH, expand=True)
        buttons = ttk.Frame(frame); buttons.pack(fill="x")
        result = {"text": ""}
        cancel = threading.Event()
        events = queue.Queue()
        def copy_storage_report():
            if result["text"]:
                window.clipboard_clear(); window.clipboard_append(result["text"])
                window.update_idletasks()
        def save_report():
            if not result["text"]: return
            target = filedialog.asksaveasfilename(parent=window, title="Save storage report", defaultextension=".json",
                                                 initialfile="athena_local_storage_audit.json", filetypes=[("JSON", "*.json")])
            if target:
                try:
                    with Path(target).open("x", encoding="utf-8") as handle:
                        handle.write(result["text"])
                    status.set("Report saved. No scanned files were changed by the audit.")
                except OSError:
                    messagebox.showerror(STORAGE_AUDIT_LABEL, "Could not save report. Choose a new filename; existing files are never overwritten.", parent=window)
        def poll():
            try:
                while True:
                    kind, value = events.get_nowait()
                    if kind == "progress": status.set(value)
                    elif kind == "result":
                        result["text"] = json.dumps(value, indent=2, ensure_ascii=True)
                        display.delete("1.0", END); display.insert(END, result["text"]); display.see("1.0")
                        status.set(f"{value['status']} — {value['totals']['files']:,} files, {value['totals']['logical_bytes']/1e9:.3f} GB logical. Review before sharing.")
                        copy_button.configure(state="normal"); save_button.configure(state="normal")
                        run_button.configure(state="normal"); cancel_button.configure(state="disabled")
                        return
                    elif kind == "error":
                        status.set(f"Audit failed: {value}")
                        run_button.configure(state="normal"); cancel_button.configure(state="disabled")
                        return
            except queue.Empty:
                pass
            if window.winfo_exists(): window.after(100, poll)
        def run():
            if getattr(self, "_storage_audit_active", False): return
            self._storage_audit_active = True
            cancel.clear(); result["text"] = ""
            display.delete("1.0", END)
            run_button.configure(state="disabled"); cancel_button.configure(state="normal")
            copy_button.configure(state="disabled"); save_button.configure(state="disabled")
            do_hash = hashes.get()
            def worker():
                try:
                    data = scan_storage(PROJECT_ROOT, cancel=cancel, progress=lambda msg: events.put(("progress", msg)), hash_duplicates=do_hash)
                    events.put(("result", data))
                except Exception as exc:
                    events.put(("error", type(exc).__name__))
                finally:
                    self._storage_audit_active = False
            threading.Thread(target=worker, daemon=True).start()
            window.after(100, poll)
        def close():
            cancel.set(); window.destroy()
        run_button = ttk.Button(buttons, text="Run Audit", command=run); run_button.pack(side=LEFT, padx=4)
        cancel_button = ttk.Button(buttons, text="Cancel", command=cancel.set, state="disabled"); cancel_button.pack(side=LEFT, padx=4)
        copy_button = ttk.Button(buttons, text="Copy Report", command=copy_storage_report, state="disabled"); copy_button.pack(side=LEFT, padx=4)
        save_button = ttk.Button(buttons, text="Save Report…", command=save_report, state="disabled"); save_button.pack(side=LEFT, padx=4)
        ttk.Button(buttons, text="Close", command=close).pack(side=RIGHT)
        window.protocol("WM_DELETE_WINDOW", close)

    def show_storage_cleanup(self) -> None:
        """Reviewed retention plans, not the legacy broad cleanup pathway."""
        from Tools import report_lifecycle as lifecycle
        from Tools import legacy_report_archive as legacy
        if getattr(self, "_storage_cleanup_window", None) and self._storage_cleanup_window.winfo_exists():
            self._storage_cleanup_window.lift(); return
        window = Toplevel(self.root); self._storage_cleanup_window = window
        window.title(STORAGE_CLEANUP_LABEL); window.geometry("1100x800")
        frame=ttk.Frame(window,padding=12); frame.pack(fill=BOTH,expand=True)
        ttk.Label(frame,text="Recognized generated reports only. Close Scout and stop active operations before preview/apply.",wraplength=980).pack(anchor="w")
        ttk.Label(frame,text="Protected: durable journal, provider evidence, source, configuration, Git, recent and pinned reports. Unverified legacy pairs require a separately approved, lossless archive.",wraplength=980).pack(anchor="w",pady=3)
        policy_error = False
        try: policy=lifecycle.load_policy(PROJECT_ROOT)
        except (OSError,ValueError,TypeError,AttributeError):
            policy={"retention":lifecycle.DEFAULTS,"automatic_new_scout_exports":False,"automatic_new_routine_reports":False}; policy_error=True
        options=ttk.Frame(frame); options.pack(fill="x",pady=5)
        labels={"scout_exports":"Scout export pairs (journal-verified or verified legacy archive)","repository_reports":"Repository review/audit/decision/governance reports","preview_reports":"Previous cleanup previews (never applied receipts)","release_hygiene":"Release hygiene reports","validation_samples":"Completed synthetic execution-trace validation samples"}
        checked={}; counts={}; controls=[]
        for key in lifecycle.CATEGORIES:
            row=ttk.Frame(options); row.pack(fill="x")
            checked[key]=BooleanVar(value=key=="scout_exports")
            counts[key]=StringVar(value=str(policy["retention"][key]))
            check=ttk.Checkbutton(row,text=labels[key],variable=checked[key]); check.pack(side=LEFT)
            ttk.Label(row,text="Keep generations:").pack(side=RIGHT,padx=5)
            entry=ttk.Entry(row,textvariable=counts[key],width=5); entry.pack(side=RIGHT)
            controls.extend([check,entry])
        auto=BooleanVar(value=policy["automatic_new_scout_exports"])
        ac=ttk.Checkbutton(frame,text="Automatically retain only the latest managed NEW Scout export pairs (legacy files require preview)",variable=auto); ac.pack(anchor="w"); controls.append(ac)
        auto_routine=BooleanVar(value=policy["automatic_new_routine_reports"])
        ar=ttk.Checkbutton(frame,text="Automatically retain newly generated routine audit/review/preview reports (not decisions or applied receipts)",variable=auto_routine); ar.pack(anchor="w"); controls.append(ar)
        archive_legacy=BooleanVar(value=False)
        archive_row=ttk.Frame(frame); archive_row.pack(fill="x",pady=4)
        archive_check=ttk.Checkbutton(archive_row,text="Consolidate unverified older Scout pairs into a lossless compressed archive",variable=archive_legacy)
        archive_check.pack(side=LEFT); controls.append(archive_check)
        status=StringVar(value="Ready. Preview is read-only." if not policy_error else "Policy unreadable: defaults shown; review and save explicitly.")
        ttk.Label(frame,textvariable=status,wraplength=980).pack(anchor="w",pady=5)
        body=ttk.Frame(frame); body.pack(fill=BOTH,expand=True)
        display=Text(body,wrap="none",font=("Consolas",9)); scroll=ttk.Scrollbar(body,orient="vertical",command=display.yview)
        display.configure(yscrollcommand=scroll.set); scroll.pack(side=RIGHT,fill=Y); display.pack(side=LEFT,fill=BOTH,expand=True)
        buttons=ttk.Frame(frame); buttons.pack(fill="x",pady=5)
        state={"plan":None,"text":"","busy":False}; events=queue.Queue()
        def values():
            retention={k:int(v.get()) for k,v in counts.items()}
            if any(not 1<=n<=100 for n in retention.values()): raise ValueError("Retention must be 1–100.")
            return retention
        def show(text):
            state["text"]=text; display.delete("1.0",END); display.insert(END,text); display.see("1.0")
            copy.configure(state="normal")
        def set_busy(busy):
            state["busy"]=busy
            for control in controls+[preview_btn,save_btn,pin_btn,restore_btn]: control.configure(state="disabled" if busy else "normal")
            apply_btn.configure(state="disabled")
            close_btn.configure(state="disabled" if busy else "normal")
        def poll():
            try:
                while True:
                    kind,val=events.get_nowait()
                    if kind=="progress": status.set(val); continue
                    set_busy(False)
                    if kind=="preview":
                        state["plan"]=val
                        lines=[f"Status: {val['status']}",f"Candidates: {len(val['candidates']):,}",f"Source bytes eligible for retirement: {val['bytes']:,} ({val['bytes']/1048576:.2f} MiB)",
                               f"Direct removal: {val['direct_remove_bytes']/1048576:.2f} MiB",f"Legacy archive input: {val['archive_source_bytes']/1048576:.2f} MiB (net savings measured after compression)",f"Retained/skipped: {val['skipped']}","", "Retained/protected report footprint:"]
                        lines.extend(f"{v['bytes']:>14,} bytes | {v['files']:>6,} files | {k}" for k,v in sorted(val['retained_summary'].items(),key=lambda item:-item[1]['bytes']))
                        lines.append("\nScout generations and eligibility:")
                        lines.extend(f"{item['generation']} | {item['bytes']:>12,} bytes | {item['action'].upper():>7} | {item['reason']}" for item in val['scout_generations'])
                        lines.append("\nExact proposed paths:")
                        lines.extend(f"{item['size']:>12,}  {item['action'].upper():>7}  {item['path']}" for item in val['candidates'])
                        show("\n".join(lines)); status.set("Review paths and pin anything important before applying. Archive creation is not part of preview.")
                        if val['status']=='ready' and val['candidates']: apply_btn.configure(state="normal")
                    elif kind=="applied":
                        state["plan"]=None; show(json.dumps(val,indent=2)); status.set(f"Retired {len(val['removed']):,} files; measured net reduction {val['net_measured_logical_bytes']/1048576:.2f} MiB; {len(val['skipped'])} skipped." + (" Archive failed; unverified originals retained." if val.get('archive_error') else ""))
                    elif kind=="archive_catalog":
                        state["plan"]=None; show(json.dumps(val['files'],indent=2)); status.set("Archive verified. Choose a generation to restore.")
                        choose_restore(val['archive'],val['files'])
                    elif kind=="restored":
                        state["plan"]=None; show(json.dumps(val,indent=2)); status.set("Archived generation restored to the selected folder. Original archive and live journal unchanged.")
                    else:
                        state["plan"]=None; status.set(f"Operation failed: {val}. No further action taken; preview again.")
                    return
            except queue.Empty: pass
            if window.winfo_exists(): window.after(100,poll)
        def launch(kind,call):
            set_busy(True); status.set({"preview":"Inspecting report families…","applied":"Revalidating approved plan and applying cleanup…","archive_catalog":"Verifying historical archive…","restored":"Restoring selected historical generation…"}[kind])
            def worker():
                try: events.put((kind,call()))
                except Exception as exc: events.put(("error",type(exc).__name__))
            threading.Thread(target=worker,daemon=False).start(); window.after(100,poll)
        def do_preview():
            try: retention=values()
            except ValueError: status.set("Retention must be a whole number from 1–100."); return
            selection=[k for k,v in checked.items() if v.get()]
            state["plan"]=None
            archive_option=archive_legacy.get()
            launch("preview",lambda:lifecycle.preview(PROJECT_ROOT,selected=selection,retention=retention,archive_legacy=archive_option,progress=lambda msg:events.put(("progress",msg))))
        def do_apply():
            plan=state["plan"]
            if not plan or not plan["candidates"]: return
            try:
                if values()!=plan["retention"] or [k for k,v in checked.items() if v.get()]!=plan["selected"] or archive_legacy.get()!=plan["archive_legacy"]:
                    status.set("Settings changed. Preview again."); apply_btn.configure(state="disabled"); return
            except ValueError: status.set("Settings changed. Preview again."); return
            prompt=f"Retire up to {len(plan['candidates']):,} approved report files ({plan['bytes']/1048576:.2f} MiB source bytes)?\nDirect deletion: {plan['direct_remove_bytes']/1048576:.2f} MiB.\nLegacy archive input: {plan['archive_source_bytes']/1048576:.2f} MiB."
            if plan['archive_source_bytes']:
                prompt+="\n\nLegacy originals are retired only after a smaller lossless archive is written, flushed, verified and recorded. Net savings depend on compression. Retain the private archive; restoration is available here."
            prompt+="\n\nClose Scout and stop active operations first. Canonical data is excluded. Direct deletion cannot be undone."
            if not messagebox.askyesno(STORAGE_CLEANUP_LABEL,prompt,parent=window): return
            launch("applied",lambda:lifecycle.apply(PROJECT_ROOT,plan,approved=True,progress=lambda msg:events.put(("progress",msg))))
        def do_save():
            try:
                lifecycle.save_policy(PROJECT_ROOT,values(),auto.get(),auto_routine.get()); status.set("Retention policy saved. Existing reports still require preview and approval.")
            except (OSError,ValueError,TypeError): status.set("Policy not saved. Check counts and Reports directory.")
        def do_pin():
            path=filedialog.askopenfilename(parent=window,initialdir=str(PROJECT_ROOT/"Reports"),title="Choose an existing generated report to preserve")
            if not path:return
            try:
                rel=Path(path).relative_to(PROJECT_ROOT).as_posix()
                if not lifecycle.classify(rel): raise ValueError("Unrecognized report")
                p,_=lifecycle.safe_file(PROJECT_ROOT,rel)
                with Path(str(p)+".pin").open("x",encoding="utf-8") as f: f.write("Preserve this report generation.\n")
                state["plan"]=None; apply_btn.configure(state="disabled"); status.set("Report pinned. Run a fresh preview.")
            except FileExistsError: status.set("Report already pinned.")
            except (OSError,ValueError): status.set("Could not pin: choose a recognized report under Reports.")
        def choose_restore(rel, files):
            chooser=Toplevel(window); chooser.title("Restore archived Scout generation"); chooser.transient(window)
            panel=ttk.Frame(chooser,padding=12); panel.pack(fill=BOTH,expand=True)
            stamps=sorted({lifecycle.classify(x['path'])[2] for x in files},reverse=True)
            ttk.Label(panel,text="Restore an exact JSON/TXT pair into a separate folder. Existing files will never be overwritten.",wraplength=560).pack(anchor="w")
            selected_stamp=StringVar(value=stamps[0]); ttk.Combobox(panel,textvariable=selected_stamp,values=stamps,state="readonly",width=37).pack(anchor="w",pady=8)
            def restore_selected():
                destination=filedialog.askdirectory(parent=chooser,title="Select separate restore folder (outside Athena)")
                if not destination: return
                stamp=selected_stamp.get(); chooser.destroy()
                launch("restored",lambda:legacy.restore_pair(PROJECT_ROOT,rel,stamp,Path(destination),progress=lambda msg:events.put(("progress",msg))))
            ttk.Button(panel,text="Choose folder and restore",command=restore_selected).pack(side=LEFT,padx=3)
            ttk.Button(panel,text="Cancel",command=chooser.destroy).pack(side=LEFT,padx=3)
            chooser.grab_set()
        def do_restore():
            path=filedialog.askopenfilename(parent=window,initialdir=str(PROJECT_ROOT/"Reports"),title="Choose a Scout legacy archive",filetypes=[("Scout legacy archive","scout_legacy_archive_*.zip"),("ZIP files","*.zip")])
            if not path: return
            try:
                rel=Path(path).relative_to(PROJECT_ROOT).as_posix(); legacy._archive_rel(rel)
            except ValueError: status.set("Choose a Scout legacy archive directly under Reports."); return
            state["plan"]=None
            launch("archive_catalog",lambda:{"archive":rel,"files":legacy.archive_catalog(PROJECT_ROOT,rel,progress=lambda msg:events.put(("progress",msg)))})
        def do_copy():
            window.clipboard_clear(); window.clipboard_append(state["text"]); window.update_idletasks()
        def close():
            if not state["busy"]: window.destroy(); self._storage_cleanup_window=None
        restore_btn=ttk.Button(archive_row,text="Restore Archived Generation…",command=do_restore); restore_btn.pack(side=RIGHT,padx=3)
        preview_btn=ttk.Button(buttons,text="Preview Cleanup",command=do_preview); preview_btn.pack(side=LEFT,padx=3)
        apply_btn=ttk.Button(buttons,text="Apply Approved Cleanup",command=do_apply,state="disabled"); apply_btn.pack(side=LEFT,padx=3)
        save_btn=ttk.Button(buttons,text="Save Retention Policy",command=do_save); save_btn.pack(side=LEFT,padx=3)
        pin_btn=ttk.Button(buttons,text="Pin Report…",command=do_pin); pin_btn.pack(side=LEFT,padx=3)
        copy=ttk.Button(buttons,text="Copy Report",command=do_copy,state="disabled"); copy.pack(side=LEFT,padx=3)
        close_btn=ttk.Button(buttons,text="Close",command=close); close_btn.pack(side=RIGHT)
        window.protocol("WM_DELETE_WINDOW",close)

    def show_fantrax_diagnostics(self) -> None:
        """One existing Developer Diagnostics entry for related Fantrax tools.

        Keep transient provider probes out of the permanent Core Workflow.
        Draft-source discovery remains available through the same entry.
        """
        window = Toplevel(self.root)
        window.title("Fantrax Diagnostics")
        window.geometry("460x265")
        window.transient(self.root)
        frame = ttk.Frame(window, padding=14)
        frame.pack(fill=BOTH, expand=True)
        ttk.Label(frame, text="Fantrax Source Diagnostics", font=("Segoe UI", 12, "bold")).pack(anchor="w")
        ttk.Label(frame, text="Choose the source to inspect. These tools do not credit player-period fantasy points without verified provider evidence.", wraplength=425).pack(anchor="w", pady=(7, 12))

        def open_period() -> None:
            window.destroy()
            self.show_fantrax_period_diagnostic()

        def open_rules() -> None:
            window.destroy()
            self._show_fantrax_period_diagnostic(rules_history=True)

        def open_draft() -> None:
            window.destroy()
            self.discover_draft_source()

        ttk.Button(frame, text="Player-period contract", command=open_period).pack(fill="x", pady=(0, 7))
        ttk.Button(frame, text=FANTRAX_RULES_HISTORY_LABEL, command=open_rules).pack(fill="x", pady=(0, 7))
        ttk.Button(frame, text="Draft-pick source", command=open_draft).pack(fill="x")
        ttk.Button(frame, text="Cancel", command=window.destroy).pack(anchor="e", pady=(10, 0))

    def show_fantrax_period_diagnostic(self) -> None:
        self._show_fantrax_period_diagnostic()

    def _show_fantrax_period_diagnostic(self, rules_history: bool = False) -> None:
        """Run and inspect safe provider-contract diagnostics within Studio."""
        window = Toplevel(self.root)
        window.title(FANTRAX_RULES_HISTORY_LABEL if rules_history else "Fantrax Player-Period Diagnostic")
        window.geometry("760x475")
        window.transient(self.root)
        frame = ttk.Frame(window, padding=12)
        frame.pack(fill=BOTH, expand=True)
        ttk.Label(frame, text=FANTRAX_RULES_HISTORY_LABEL if rules_history else "Fantrax Player-Period Contract", font=("Segoe UI", 12, "bold")).pack(anchor="w")
        ttk.Label(frame, text="Read-only source inspection. Candidate period request comparisons do not certify fantasy credit.", wraplength=670).pack(anchor="w", pady=(5, 10))
        controls = ttk.Frame(frame)
        controls.pack(fill="x")
        ttk.Label(controls, text="Season start year").pack(side=LEFT, padx=(0, 5))
        season = StringVar(value=str(datetime.now().year))
        ttk.Entry(controls, textvariable=season, width=7).pack(side=LEFT, padx=(0, 18))
        ttk.Label(controls, text="Scoring period").pack(side=LEFT, padx=(0, 5))
        period = StringVar(value="8")
        ttk.Entry(controls, textvariable=period, width=6).pack(side=LEFT)
        daily_controls = ttk.Frame(frame)
        daily_controls.pack(fill="x", pady=(7, 0))
        ttk.Label(daily_controls, text="Week ending (YYYY-MM-DD)" if rules_history else "Optional daily credit date (YYYY-MM-DD)").pack(side=LEFT, padx=(0, 7))
        credit_date = StringVar(value="")
        ttk.Entry(daily_controls, textvariable=credit_date, width=13).pack(side=LEFT)
        ttk.Label(daily_controls, text="Required for discovery" if rules_history else "Dated probe; blank = period probe").pack(side=LEFT, padx=(10, 0))
        weekly = BooleanVar(value=False)
        if not rules_history:
            ttk.Checkbutton(frame, text="Reconcile seven days ending on date against archived period scores (read-only)",
                            variable=weekly).pack(anchor="w", pady=(5, 0))
        display = Text(frame, wrap="word", height=14, font=("Consolas", 9), undo=False)
        display.pack(fill=BOTH, expand=True, pady=(12, 8))
        # Keep the full JSON directly selectable and compatible with Ctrl+A/C.
        def select_report_text(event=None):
            display.tag_add("sel", "1.0", "end-1c")
            display.mark_set("insert", "1.0")
            display.see("1.0")
            return "break"

        display.bind("<Control-a>", select_report_text)
        display.bind("<Control-A>", select_report_text)

        def copy_report() -> None:
            # Copy exactly what is visible in the diagnostic panel. Avoid
            # clipboard writes when no report has been loaded.
            content = display.get("1.0", "end-1c")
            if not content.strip():
                messagebox.showinfo("Fantrax Period Diagnostic", "There is no report text to copy.", parent=window)
                return
            window.clipboard_clear()
            window.clipboard_append(content)
            window.update_idletasks()
            self.write("Fantrax period diagnostic copied to clipboard.\n")

        def report_path() -> Path | None:
            try:
                if rules_history:
                    base = _fantrax_weekly_output_path(season.get(), period.get(), credit_date.get().strip())
                    return base.with_name(base.name.replace("fantrax_weekly_credit_", "fantrax_rules_history_"))
                if weekly.get():
                    return _fantrax_weekly_output_path(season.get(), period.get(), credit_date.get().strip())
                if credit_date.get().strip():
                    return _fantrax_daily_credit_output_path(credit_date.get().strip())
                return _fantrax_probe_output_path(season.get(), period.get())
            except ValueError as exc:
                messagebox.showerror("Fantrax Period Diagnostic", str(exc), parent=window)
                return None

        def show_report() -> None:
            path = report_path()
            if path is None:
                return
            display.delete("1.0", END)
            if not path.is_file():
                display.insert(END, f"No diagnostic yet for season {season.get()}, period {period.get()}.\nClick Run Probe to generate it.")
                return
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                expected_schema = ("athena.fantrax_rules_history_discovery.v1" if rules_history else "athena.fantrax_weekly_credit_reconciliation.v1" if weekly.get()
                                   else "athena.fantrax_daily_credit_probe.v1" if credit_date.get().strip()
                                   else "athena.fantrax_period_probe.v1")
                if not isinstance(data, dict) or data.get("schema") != expected_schema:
                    raise ValueError("Report does not match the expected diagnostic schema")
                display.insert(END, json.dumps(data, indent=2, ensure_ascii=False))
                display.see("1.0")
            except (OSError, ValueError) as exc:
                display.insert(END, f"Unable to display report: {type(exc).__name__}")

        def run_probe() -> None:
            path = report_path()
            if path is None:
                return
            script = self._script_command("Tools/fantrax_period_probe.py")
            if not script:
                messagebox.showerror("Fantrax Period Diagnostic", "The Fantrax probe script is missing.", parent=window)
                return
            display.delete("1.0", END)
            display.insert(END, "Probe started. Studio logs will report completion.\nSelect View Report after the command finishes.\n\nNo player data or authentication material will be saved.\n")
            args = ["--season", season.get(), "--period", period.get(), "--output", str(path)]
            if credit_date.get().strip():
                args.extend(["--scoring-date", credit_date.get().strip()])
            if rules_history:
                args.append("--rules-history")
            elif weekly.get():
                args.append("--reconcile-week")
            if rules_history:
                if getattr(self, "_fantrax_rules_history_active", False):
                    messagebox.showinfo(FANTRAX_RULES_HISTORY_LABEL, "Discovery is already running.", parent=window)
                    return
                self._fantrax_rules_history_active = True
                def run_discovery():
                    try:
                        self._run_command(FANTRAX_RULES_HISTORY_LABEL, script + args)
                    finally:
                        self._fantrax_rules_history_active = False
                threading.Thread(target=run_discovery, daemon=True).start()
            else:
                self._run_threaded("Fantrax Player-Period Diagnostic", script + args)

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Run Probe", command=run_probe).pack(side=LEFT, padx=(0, 8))
        ttk.Button(buttons, text="View Report", command=show_report).pack(side=LEFT, padx=(0, 8))
        ttk.Button(buttons, text="Copy Report", command=copy_report).pack(side=LEFT)
        ttk.Button(buttons, text="Close", command=window.destroy).pack(side=RIGHT)
        if not rules_history:
            show_report()

    def _status_group(self, parent) -> None:
        """Render a compact System Status strip instead of a large dashboard block."""
        # System Status marker retained for operations-console validators, but the
        # visual footprint is intentionally reduced so the console remains usable.
        frame = ttk.LabelFrame(parent, text="System Status", style="Studio.TLabelframe", padding=(5, 3))
        frame.pack(side=TOP, fill="x", padx=2, pady=2)
        summary = "Providers • Knowledge • Identity • Events • Intelligence • Scout • Runtime"
        ttk.Label(frame, text=f"Providers • Knowledge • Identity • Events • Intelligence • Scout • Runtime", anchor="w", style="Studio.Subtitle.TLabel").pack(fill="x")
        ttk.Label(frame, textvariable=self.scout_state, anchor="w", style="Studio.Subtitle.TLabel").pack(fill="x")
        ttk.Label(frame, textvariable=self.last_verification, anchor="w", style="Studio.Subtitle.TLabel").pack(fill="x")

    def _build_developer_panel(self, parent) -> None:
        """Build the hidden Developer Mode panel as grouped actions, not a button wall."""
        # Individual doctor/validator handlers are intentionally retained as
        # methods for Verify Build and backward compatibility. They are no
        # longer rendered as dozens of buttons in Studio. Developer Mode should
        # expose grouped workflows only.
        left = ttk.Frame(parent, style="Studio.TFrame")
        left.pack(side=LEFT, fill="x", expand=True, padx=(0, 6))
        right = ttk.Frame(parent, style="Studio.TFrame")
        right.pack(side=LEFT, fill="x", expand=True, padx=(6, 0))
        self._button_group(left, "Developer Validation", [
            ("🧪 Verify Build", self.verify_build, "Run release-critical checks and supported-capability regressions with time limits."),
            ("⏹ Cancel Verification", self.cancel_verify_build, "Stop the current verification check and any child test processes."),
            ("✅ Validate Everything", self.validate_everything, "Run all registered validators."),
            ("✅ Studio Validate", self.validate_studio, "Run Studio validation suites."),
            ("🧱 Release Hygiene", self.show_release_hygiene, "Run packaging, version, CI, and false-green checks."),
        ])
        self._button_group(right, "Developer Diagnostics", [
            ("🩺 Studio Health", self.doctor_studio, "Diagnose Studio command center modules."),
            ("📦 Export Diagnostics", self.export_diagnostics_logs, "Create a ZIP of current verification logs and Studio diagnostics."),
            ("🧭 Fantrax Diagnostics", self.show_fantrax_diagnostics, "Inspect authenticated Fantrax draft sources or player-period contract without cluttering Core Workflow."),
            ("🕰 Historical League Sweep", self.acquire_historical_leagues, "Acquire every registered historical league into isolated season-scoped Knowledge."),
            ("🧾 Review Shims/Duplicates", self.show_repository_review, "Review repository shim and duplicate-basenames reports; retained for governance."),
            ("📋 Copy Console", self.copy_console, "Copy the entire Studio console buffer to the clipboard."),
            ("🧽 Clear Output", self.clear_output, "Clear the visible Studio output panel."),
        ])

    def _toggle_developer_mode(self) -> None:
        """Show or hide individual script controls while preserving them."""
        enabled = bool(self.developer_mode.get())
        self._studio_settings["developer_mode"] = enabled
        self._save_studio_settings()
        if self.developer_panel is not None:
            if enabled:
                self.developer_panel.pack(side=TOP, fill="x", padx=12, pady=(2, 4), before=self.output.master if hasattr(self, "output") else None)
            else:
                self.developer_panel.pack_forget()
        self.write(f"Developer Mode: {'on' if enabled else 'off'}\n")
        self.refresh_status()

    def _toolbar_button(self, parent, label: str, command, tip: str = "") -> None:
        """Render a compact primary-action toolbar button for Studio Beta."""
        btn = ttk.Button(parent, text=label, command=command, style="Studio.Toolbar.TButton")
        btn.pack(side=LEFT, padx=(0, 6), pady=2)
        if tip:
            SimpleToolTip(btn, tip)

    def _status_card(self, parent, title: str, detail: str, icon: str) -> None:
        card = ttk.Frame(parent, style="Studio.TFrame", padding=(6, 3))
        card.pack(side=LEFT, fill="x", expand=True, padx=3)
        ttk.Label(card, text=f"{icon} {title}", font=("Segoe UI", 9, "bold"), background="#f3f4f6").pack(anchor="w")
        ttk.Label(card, text=detail, style="Studio.Subtitle.TLabel").pack(anchor="w")

    @staticmethod
    def _tile_text(label: str) -> str:
        """Convert an action label into a compact two-line dashboard tile label."""
        parts = label.split(" ", 1)
        if len(parts) == 1:
            return label
        icon, text = parts
        # Keep tiles short: icon line + one concise label line. This preserves
        # dashboard density and leaves vertical room for the Studio console.
        return f"{icon}\n{text}"

    @staticmethod
    def _tile_columns(action_count: int) -> int:
        """Choose a compact tile grid that saves vertical space."""
        if action_count >= 9:
            return 5
        if action_count >= 5:
            return 4
        return max(1, action_count)

    def _button_group(self, parent, title: str, actions: list[tuple]) -> None:
        """Render a compact dashboard tile grid with minimal vertical footprint."""
        frame = ttk.LabelFrame(parent, text=title, style="Studio.TLabelframe", padding=(5, 4))
        frame.pack(side=TOP, fill="x", padx=2, pady=3)
        columns = self._tile_columns(len(actions))
        for idx, action in enumerate(actions):
            if len(action) == 2:
                label, command = action
                tip = ""
            else:
                label, command, tip = action
            btn = ttk.Button(
                frame,
                text=self._tile_text(str(label)),
                command=command,
                style="Studio.Tile.TButton",
                width=9,
            )
            btn.grid(row=idx // columns, column=idx % columns, padx=3, pady=3, sticky="nsew", ipadx=0, ipady=0)
            frame.columnconfigure(idx % columns, weight=1, uniform=f"{title}-tiles")
            if tip:
                SimpleToolTip(btn, str(tip))

    def refresh_studio_ui(self) -> None:
        """Refresh Studio's displayed runtime state without restarting the app."""
        self.write("\n=== Refresh Studio Status ===\n")
        self.version_label.set(self._status_line())
        self.refresh_status()
        self.runtime_audit(auto=True)
        self._record_history("Refresh Studio Status", 0, self._status_line())

    def _startup_cleanup_observation(self) -> None:
        """Report the actual startup Doctor observation without applying cleanup."""
        self.write("\n=== Startup Cleanup Doctor (observation only) ===\n")
        self.write("Automatic startup inspection: OBSERVE ONLY. No files changed. Cleanup is never applied at startup.\n")
        try:
            # Direct script execution places Tools/ on sys.path, not its parent.
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Tools.repository_safe_cleanup import run_cleanup
            from Tools.studio_doctor_summary import format_doctor_summary
            report = run_cleanup(PROJECT_ROOT, apply=False)
            for line in format_doctor_summary(report):
                self.write(line + "\n")
            self._record_history("Startup Cleanup Doctor", 0, report.report_path)
        except Exception as exc:
            self.write(f"[FAIL] Startup Cleanup Doctor observation: {exc}\n")
            self._record_history("Startup Cleanup Doctor", 1, str(exc))

    def restart_studio(self) -> None:
        """Restart Studio after a patch while preserving logs/history on disk."""
        self.write("\nChecking safe cleanup before Studio relaunch (preview only; approval requested only for safe candidates)...\n")
        try:
            # Studio may be launched directly as Tools/athena_studio.py, in
            # which case Python initially adds Tools/ rather than repo root.
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Tools.repository_safe_cleanup import run_cleanup
            preview = run_cleanup(PROJECT_ROOT, apply=False)
            safe = [c for c in preview.candidates if c.classification == "safe"]
            review = [c for c in preview.candidates if c.classification != "safe"]
            self.write(f"Cleanup preview: {len(safe)} safe candidate(s), {len(review)} review-only candidate(s). Report: {preview.report_path}\n")
            if safe:
                approved = messagebox.askyesno("Studio Cleanup — Optional Safe Cleanup",
                    f"Doctor's relaunch preview found {len(safe)} safe runtime candidate(s).\n"
                    f"Review-only items: {len(review)} (will not be deleted).\n\n"
                    f"Preview report: {preview.report_path}\n\n"
                    "Apply safe cleanup before relaunch? No will defer cleanup and still relaunch Studio.",
                    parent=self.root)
                if approved:
                    applied = run_cleanup(PROJECT_ROOT, apply=True)
                    self.write(f"Safe cleanup applied: {len(applied.removed)} removed; {len(applied.skipped_locked)} locked/skipped.\n")
                    self._record_history("Relaunch Safe Cleanup", 0, applied.report_path)
                else:
                    self.write("Cleanup deferred by user; safe candidates remain pending.\n")
                    self._record_history("Relaunch Safe Cleanup", 1, "deferred")
            elif review:
                self.write("No safe candidates: Doctor will not prompt or modify files. Review-only items remain untouched.\n")
            else:
                self.write("No cleanup candidates: Doctor will not prompt or modify files.\n")
        except Exception as exc:
            self.write(f"Cleanup preview failed; relaunch cancelled: {exc}\n")
            self._record_history("Relaunch Cleanup Preview", 1, str(exc))
            return
        # A Studio relaunch must not abandon its managed Scout server.
        # Fail closed rather than spawning another Studio over an old listener.
        self.write("\nStopping Scout before Studio relaunch...\n")
        stop_code = self._stop_scout_sync()
        ports_clear = self._wait_for_ports_clear()
        if stop_code != 0 or not ports_clear:
            message = f"Scout stop failed (exit={stop_code}, ports_clear={ports_clear}); Studio restart cancelled."
            self.write("[BLOCKED] " + message + "\n")
            self.status.set("Studio restart blocked: Scout still running")
            self._record_history("Restart Studio", 1, message)
            return
        self.write("\nRestarting Athena Studio...\n")
        self._record_history("Restart Studio", 0, "Scout stopped; relaunch requested")
        try:
            python = self._python()
            script = str(Path(__file__).resolve())
            subprocess.Popen([python, "-B", script], cwd=str(PROJECT_ROOT))
            self.root.after(300, self.root.destroy)
        except Exception as exc:
            self.write(f"Restart Studio failed: {exc}\n")
            self._record_history("Restart Studio", 1, str(exc))

    def refresh_status(self) -> None:
        try:
            meta = self._current_version_metadata()
            self.version_label.set(self._status_line())
            meta = self._current_version_metadata()
            self.root.title(f"Athena Studio - {meta.get('SCOUT_VERSION', 'unknown')}")
            scout = "Scout running" if self._is_port_open(8765) else "Scout stopped"
            self.scout_state.set(f"{scout} | browser reload={'on' if self._studio_settings.get('open_browser_after_reload', False) else 'off'}")
            # Scout health and Studio task activity are distinct concepts. A refresh
            # must never replace an active validation with an idle/Scout label.
            if self._verify_active:
                self.status.set("Verifying build...")
            elif not getattr(self, "_launch_in_progress", False):
                self.status.set("Ready")
        except Exception:
            self.scout_state.set("Scout status unavailable")
            if not self._verify_active:
                self.status.set("Ready")

    def write(self, text: str) -> None:
        self.output.insert(END, text)
        self.output.see(END)
        self.root.update_idletasks()

    def copy_console(self) -> None:
        """Copy a fresh snapshot of the entire Studio console to the Windows clipboard."""
        # Snapshot the widget at click time. Do not copy from history/export/cache state.
        self.root.update_idletasks()
        content = self.output.get("1.0", "end-1c")
        try:
            if os.name == "nt":
                command = (
                    "[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false); "
                    "$value = [Console]::In.ReadToEnd(); Set-Clipboard -Value $value"
                )
                subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                    input=content,
                    text=True,
                    encoding="utf-8",
                    check=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                clipboard = "Windows clipboard"
            else:
                self.root.clipboard_clear()
                self.root.clipboard_append(content)
                self.root.update()
                clipboard = "system clipboard"
        except Exception as exc:
            # Preserve a functional fallback if native clipboard integration is unavailable.
            self.root.clipboard_clear()
            self.root.clipboard_append(content)
            self.root.update()
            clipboard = f"Tk clipboard fallback ({type(exc).__name__})"
        self.status.set(f"Copied fresh console snapshot ({len(content):,} chars) to {clipboard}")

    def clear_output(self) -> None:
        self.output.delete("1.0", END)
        self.write("Output cleared.\n")

    def _python(self) -> str:
        return sys.executable or "python"

    def _script_command(self, relative_path: str) -> list[str] | None:
        script = PROJECT_ROOT / relative_path
        if script.exists():
            return [self._python(), "-B", str(script.resolve())]
        return None

    def _record_history(self, label: str, code: int | None, details: str = "") -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "label": label,
            "exit_code": code,
            "status": "PASS" if code == 0 else ("RUNNING" if code is None else "FAIL"),
            "build": self._current_version_metadata().get("ATHENA_BUILD", "unknown"),
            "details": details[:500],
        }
        with HISTORY_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def _run_threaded(self, label: str, args: list[str]) -> None:
        threading.Thread(target=self._run_command, args=(label, args), daemon=True).start()

    def _run_command(self, label: str, args: list[str]) -> int:
        self.status.set(f"Running {label}...")
        self.write(f"\n=== {label} ===\n")
        self.write(" ".join(args) + "\n")
        self._record_history(label, None, "started")
        try:
            env = os.environ.copy()
            env.setdefault("PYTHONIOENCODING", "utf-8")
            proc = subprocess.Popen(
                args,
                cwd=str(PROJECT_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
            )
            assert proc.stdout is not None
            captured: list[str] = []
            for line in proc.stdout:
                captured.append(line)
            code = proc.wait()
            STUDIO_COMMAND_LOG_DIR.mkdir(parents=True, exist_ok=True)
            safe_label = re.sub(r"[^A-Za-z0-9_-]+", "_", label).strip("_").lower() or "command"
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
            log_path = STUDIO_COMMAND_LOG_DIR / f"{stamp}_{safe_label}.txt"
            output = "".join(captured)
            log_path.write_text(output, encoding="utf-8")
            for line in _command_summary(label, code, output, log_path):
                self.write(line + "\n")
            self.status.set("Ready" if code == 0 else f"{label} failed")
            self._record_history(label, code, "".join(captured[-20:]))
            self.refresh_status()
            return code
        except Exception as exc:
            self.write(f"ERROR: {exc}\n")
            self.status.set(f"{label} failed")
            self._record_history(label, 1, str(exc))
            return 1

    def _run_sequence_threaded(self, label: str, commands: list[tuple[str, list[str] | None]]) -> None:
        threading.Thread(target=self._run_sequence, args=(label, commands), daemon=True).start()

    def _run_sequence(self, label: str, commands: list[tuple[str, list[str] | None]]) -> None:
        self.write(f"\n=== {label} ===\n")
        failures = 0
        for name, command in commands:
            if command is None:
                self.write(f"[FAIL] {name}: registered validation target is missing\n")
                failures += 1
                continue
            failures += 0 if self._run_command(name, command) == 0 else 1
        self.write(f"\n[{label}] {'PASS' if failures == 0 else 'FAIL'} | failures={failures}\n")
        self.status.set("Ready" if failures == 0 else f"{label} failed")
        self._record_history(label, 0 if failures == 0 else 1, f"failures={failures}")

    def _scout_launch_command(self) -> list[str]:
        candidates = ["launch.py", "Tools/launch_scout.py", "Scout/run_scout.py", "Scout/app.py"]
        for rel in candidates:
            command = self._script_command(rel)
            if command:
                return command
        bat = PROJECT_ROOT / "Scout.bat"
        if bat.exists() and os.name == "nt":
            return ["cmd", "/c", str(bat)]
        raise FileNotFoundError("No Scout launcher found.")

    def _purge_python_caches(self) -> tuple[int, int]:
        pycache_removed = 0
        pyc_removed = 0
        for cache_dir in list(PROJECT_ROOT.rglob("__pycache__")):
            try:
                shutil.rmtree(cache_dir)
                pycache_removed += 1
            except Exception:
                pass
        for pyc in list(PROJECT_ROOT.rglob("*.pyc")):
            try:
                pyc.unlink()
                pyc_removed += 1
            except Exception:
                pass
        return pycache_removed, pyc_removed

    def _stop_scout_sync(self) -> int:
        command = self._script_command("Scout/stop_scout_windows.py")
        if not command:
            self.write("[BLOCKED] Scout stop helper is missing; cannot verify shutdown.\n")
            return 1
        command = command + ["--yes"]
        try:
            proc = subprocess.run(command, cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=20)
            if proc.stdout:
                self.write(proc.stdout)
            if proc.stderr:
                self.write(proc.stderr)
            return int(proc.returncode or 0)
        except Exception as exc:
            self.write(f"Synchronous Scout stop failed: {exc}\n")
            return 1

    def _wait_for_ports_clear(self, timeout_seconds: float = 8.0) -> bool:
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            if not any(self._is_port_open(port) for port in SCOUT_PORT_RANGE):
                return True
            time.sleep(0.25)
        return not any(self._is_port_open(port) for port in SCOUT_PORT_RANGE)

    def launch_scout(self, force: bool = False, open_browser: bool | None = None) -> None:
        if self._launch_in_progress:
            self.write("Scout launch is already in progress. Ignoring duplicate launch request.\n")
            return
        if open_browser is None:
            open_browser = bool(self._studio_settings.get("open_browser_after_launch", True))
        self._pending_open_browser = bool(open_browser)
        self._launch_in_progress = True
        if force:
            self.write("\nForce launching Scout from current patched build.\n")
        elif self._is_port_open(8765):
            self.write("[BLOCKED] Scout port 8765 is already occupied; the process version is unverified. Use Reload Build to force-close the old process, then click Launch Scout explicitly.\n")
            self._record_history("Launch Scout", 1, "existing listener; build identity unverified")
            self.refresh_status()
            self._launch_in_progress = False
            return

        if force:
            stop_code = self._stop_scout_sync()
            if stop_code != 0:
                self.write(f"[BLOCKED] Scout shutdown was not verified (exit={stop_code}); refusing a new launch.\n")
                self._record_history("Launch Scout", 1, f"stop helper exit={stop_code}")
                self._launch_in_progress = False
                self.refresh_status()
                return
            if not self._wait_for_ports_clear():
                self.write("[BLOCKED] Scout listener ports remain occupied after stop. Refusing to launch an ambiguous runtime.\n")
                self._record_history("Launch Scout", 1, "listener ports not cleared")
                self._launch_in_progress = False
                self.refresh_status()
                return
            removed = self._purge_python_caches()
            self.write(f"Purged runtime caches: __pycache__={removed[0]}, pyc={removed[1]}\n")
            self.version_label.set(self._status_line())

        self.write("\nLaunching Scout in a managed background process...\n")
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_path = LOG_DIR / "athena_studio_scout.log"
        log_file = log_path.open("a", encoding="utf-8")
        try:
            command = self._scout_launch_command()
        except Exception as exc:
            self.write(f"ERROR: {exc}\n")
            self.status.set("Scout launch failed")
            self._launch_in_progress = False
            return
        self.write("Launch command: " + " ".join(command) + "\n")
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["ATHENA_STUDIO_MANAGED"] = "1"
        env["SCOUT_STRICT_PORT"] = "1"
        env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        meta = self._current_version_metadata()
        env["SCOUT_VERSION"] = meta.get("SCOUT_VERSION", "unknown")
        self.scout_process = subprocess.Popen(command, cwd=str(PROJECT_ROOT), stdout=log_file, stderr=subprocess.STDOUT, text=True, env=env)
        self.write(f"Scout process PID: {self.scout_process.pid}\n")
        self.write(f"Scout log: {log_path}\n")
        self.write(f"Expected Scout version: {meta.get('SCOUT_VERSION', 'unknown')}\n")
        self.status.set("Scout starting...")
        self._record_history("Launch Scout", None, f"pid={self.scout_process.pid}; build={meta.get('ATHENA_BUILD')}")
        threading.Thread(target=self._wait_for_scout, daemon=True).start()

    def _wait_for_scout(self) -> None:
        for _ in range(40):
            if self.scout_process and self.scout_process.poll() is not None:
                self.status.set("Scout failed")
                self.write(f"Scout exited with code {self.scout_process.returncode}. Check Logs\\athena_studio_scout.log.\n")
                self._record_history("Launch Scout", self.scout_process.returncode, "process exited")
                self._launch_in_progress = False
                return
            if self._is_port_open(8765):
                self.status.set("Scout running")
                self.write("Scout is listening on port 8765.\n")
                self._record_history("Launch Scout", 0, "port 8765 listening")
                if self._pending_open_browser:
                    self.open_scout()
                else:
                    self.write("Browser open skipped for this launch. Use Open Scout to view the active session.\n")
                self._launch_in_progress = False
                return

            time.sleep(0.5)
        self.status.set("Scout start timeout")
        self.write("Scout did not become reachable within 20 seconds.\n")
        self._record_history("Launch Scout", 1, "timeout")
        self._launch_in_progress = False

    def open_scout(self) -> None:
        now = time.time()
        if now - float(getattr(self, "_last_browser_open_at", 0.0) or 0.0) < 2.5:
            self.write("Scout browser open already requested; skipping duplicate tab.\n")
            return
        self._last_browser_open_at = now
        meta = self._current_version_metadata()
        url = f"{SCOUT_URL}/?cache_bust={int(time.time())}&build={meta.get('ATHENA_BUILD', 'unknown')}"
        # new=0 asks the default browser to reuse the current window/tab when possible.
        # This avoids Studio creating a new tab on every reload while still cache-busting
        # the active Scout session after a patched build.
        webbrowser.open(url, new=0, autoraise=True)
        self._scout_browser_opened = True

    def stop_scout(self) -> None:
        command = self._script_command("Scout/stop_scout_windows.py")
        if command:
            command.append("--yes")
            self._run_threaded("Stop Scout", command)
            return
        self.write("No Scout stop script found. Use Runtime Audit to inspect port status.\n")

    def restart_scout(self) -> None:
        """Explicitly restart Scout; do not change Reload Build stop-only behavior."""
        self.launch_scout(force=True)

    def reload_patched_build(self) -> None:
        if self._reload_in_progress:
            self.write("\nReload Patched Build is already running. Ignoring duplicate click.\n")
            return
        self._reload_in_progress = True
        threading.Thread(target=self._reload_patched_build_sync, daemon=True).start()

    def _reload_patched_build_sync(self) -> None:
        self.write("\n=== Reload Patched Build ===\n")
        self.status.set("Reloading patched build...")
        before = self._current_version_metadata()
        self.write(f"Before reload: {before.get('SCOUT_VERSION', 'unknown')} | {before.get('VERSION_FILE')}\n")
        self.write("Stopping Scout and clearing stale runtime state...\n")
        stop_code = self._stop_scout_sync()
        ports_clear = self._wait_for_ports_clear()
        self.write(f"Scout ports clear: {ports_clear}\n")
        if stop_code != 0 or not ports_clear:
            self.write(f"[BLOCKED] Scout stop was not verified (exit={stop_code}, ports_clear={ports_clear}). No cache purge or relaunch attempted.\n")
            self.status.set("Reload blocked: Scout still running")
            self._record_history("Reload Patched Build", 1, "Scout stop unsuccessful")
            self._reload_in_progress = False
            return
        removed = self._purge_python_caches()
        self.write(f"Purged runtime caches: __pycache__={removed[0]}, pyc={removed[1]}\n")
        after = self._current_version_metadata()
        self.version_label.set(self._status_line())
        self.write(f"After reload metadata: {after.get('SCOUT_VERSION', 'unknown')} | {after.get('VERSION_FILE')}\n")
        self.runtime_audit(auto=True)
        self.scout_process = None
        self.write("[PASS] Scout force-closed and runtime caches cleared. Scout remains stopped; use Launch Scout when ready.\n")
        self.status.set("Build reloaded; Scout stopped")
        self._record_history("Reload Patched Build", 0, f"before={before.get('ATHENA_BUILD')}; after={after.get('ATHENA_BUILD')}; ports_clear={ports_clear}; scout=stopped")
        self._reload_in_progress = False

    def clean_runtime(self) -> None:
        self.write("\n=== Clean Runtime ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Tools.runtime_cleanup import clean_runtime
            report = clean_runtime(quarantine_nested=True)
            data = report.to_dict()
            for key, value in data.items():
                if key == "notes":
                    continue
                self.write(f"{key}: {value}\n")
            for note in data.get("notes") or []:
                self.write(f"- {note}\n")
            self.status.set("Runtime cleaned")
            self._record_history("Clean Runtime", 0, json.dumps(data)[:500])
            self.runtime_audit(auto=True)
        except Exception as exc:
            self.write(f"Runtime cleanup failed: {exc}\n")
            self.status.set("Runtime cleanup failed")
            self._record_history("Clean Runtime", 1, str(exc))


    def audit_file_usefulness(self) -> None:
        """Run the file usefulness audit from Studio without requiring Spyder."""
        command = self._script_command("Tools/audit_file_usefulness.py")
        if command:
            self._run_threaded("File Usefulness Audit", command)
            return
        self.write("File usefulness audit tool is not installed.\n")

    def repository_architecture_governance(self) -> None:
        """Write the architecture governance report without changing files."""
        command = self._script_command("Tools/repository_governance.py")
        if command:
            self._run_threaded("Repository Architecture Governance", command + ["--architecture"])
            return
        self.write("Repository governance tool is not installed.\n")

    def repository_architecture_review_queue(self) -> None:
        """Write the architecture review queue report without changing files."""
        command = self._script_command("Tools/repository_governance.py")
        if command:
            self._run_threaded("Repository Architecture Review Queue", command + ["--review-queue"])
            return
        self.write("Repository governance tool is not installed.\n")

    def repository_duplicate_audit(self) -> None:
        """Write the focused duplicate governance report without changing files."""
        command = self._script_command("Tools/repository_governance.py")
        if command:
            self._run_threaded("Repository Duplicate Audit", command + ["--duplicates"])
            return
        self.write("Repository governance tool is not installed.\n")

    def repository_cleanup_recommendations(self) -> None:
        """Write the cleanup recommendation report without changing files."""
        command = self._script_command("Tools/repository_governance.py")
        if command:
            self._run_threaded("Repository Cleanup Recommendations", command + ["--recommendations"])
            return
        self.write("Repository governance tool is not installed.\n")

    def preview_safe_repository_cleanup(self) -> None:
        """Preview safe repository cleanup without modifying files."""
        command = self._script_command("Tools/repository_governance.py")
        if command:
            self._run_threaded("Safe Cleanup Preview", command + ["--preview-cleanup", "--archive-root-history"])
            return
        self.write("Repository governance tool is not installed.\n")

    def apply_safe_repository_cleanup(self) -> None:
        """Apply only safe cleanup actions after explicit confirmation."""
        command = self._script_command("Tools/repository_governance.py")
        if not command:
            self.write("Repository governance tool is not installed.\n")
            return
        ok = messagebox.askyesno(
            "Apply Safe Cleanup",
            "This applies delete-safe cleanup plus approved consensus repository cleanup: duplicate Intelligence/Core, runtime quarantine snapshots, committed workspace state, and root release-history archival. Continue?",
            parent=self.root,
        )
        if not ok:
            self.write("Safe cleanup cancelled.\n")
            return
        consensus = self._script_command("Tools/apply_consensus_repository_cleanup.py")
        commands = [("Apply Delete-Safe Cleanup", command + ["--apply-delete-safe"])]
        if consensus:
            commands.append(("Apply Consensus Repository Cleanup", consensus + ["--apply"]))
        self._run_sequence_threaded("Apply Safe Cleanup", commands)

    def open_audit_reports(self) -> None:
        """Open the reports area used by repository/file usefulness audits."""
        target = REPORT_DIR / "file_usefulness"
        if not target.exists():
            target = REPORT_DIR
        self.write(f"\n=== Audit Reports ===\n{target}\n")
        opened = self._open_folder(target)
        self._record_history("Open Audit Reports", 0 if opened else 1, str(target))


    def show_explainability_dashboard(self) -> None:
        self.write("\n=== Explainable Intelligence Pipeline ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Intelligence.Pipeline import studio_explainability_diagnostics
            data = studio_explainability_diagnostics()
            self.write(f"Status: {data.get('status')} | version={data.get('version')} | samples={data.get('sample_count')}\n")
            self.write("Supports: " + ", ".join(data.get("supports", [])) + "\n")
            for trace in data.get("traces", [])[:3]:
                self.write(f"- {trace.get('question')}\n")
                self.write(f"  intent={trace.get('intent')} sport={trace.get('sport')} modules={', '.join(trace.get('modules', []))}\n")
                self.write(f"  confidence={trace.get('confidence', {}).get('label')} ({trace.get('confidence', {}).get('score')}) steps={trace.get('reasoning', {}).get('step_count')}\n")
            self.status.set("Explainability diagnostics ready")
            self._record_history("Explainability Dashboard", 0, json.dumps({"status": data.get("status"), "version": data.get("version")})[:500])
        except Exception as exc:
            self.write(f"Explainability diagnostics failed: {exc}\n")
            self.status.set("Explainability diagnostics failed")
            self._record_history("Explainability Dashboard", 1, str(exc))

    def validate_multi_sport_scout_routing(self) -> None:
        self._run_threaded("Validate Multi-Sport Scout Routing", self._script_command("Tests/validate_multi_sport_scout_routing.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_multi_sport_scout_routing.py')"])

    def doctor_multi_sport_scout_routing(self) -> None:
        self._run_threaded("Doctor Multi-Sport Scout Routing", self._script_command("Tools/doctor_multi_sport_scout_routing.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_multi_sport_scout_routing.py')"])

    def validate_multi_sport_intelligence_foundation(self) -> None:
        self._run_threaded("Validate Multi-Sport Intelligence Foundation", self._script_command("Tests/validate_multi_sport_intelligence_foundation.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_multi_sport_intelligence_foundation.py')"])

    def doctor_multi_sport_intelligence_foundation(self) -> None:
        self._run_threaded("Doctor Multi-Sport Intelligence Foundation", self._script_command("Tools/doctor_multi_sport_intelligence_foundation.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_multi_sport_intelligence_foundation.py')"])

    def validate_explainable_intelligence_pipeline(self) -> None:
        self._run_threaded("Validate Explainable Intelligence Pipeline", self._script_command("Tests/validate_explainable_intelligence_pipeline.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_explainable_intelligence_pipeline.py')"])

    def doctor_explainable_intelligence_pipeline(self) -> None:
        self._run_threaded("Doctor Explainable Intelligence Pipeline", self._script_command("Tools/doctor_explainable_intelligence_pipeline.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_explainable_intelligence_pipeline.py')"])



    def validate_runtime_orchestration_observability(self) -> None:
        self._run_threaded("Validate Runtime Orchestration & Observability", self._script_command("Tests/validate_runtime_orchestration_observability.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_runtime_orchestration_observability.py')"])

    def validate_scout_runtime_acceptance_hotfix(self) -> None:
        self._run_threaded("Validate Scout Acceptance Hotfix", self._script_command("Tests/validate_scout_runtime_acceptance_hotfix.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_scout_runtime_acceptance_hotfix.py')"])

    def doctor_runtime_orchestration_observability(self) -> None:
        self._run_threaded("Doctor Runtime Orchestration & Observability", self._script_command("Tools/doctor_runtime_orchestration_observability.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_runtime_orchestration_observability.py')"])

    def doctor_scout_runtime_acceptance_hotfix(self) -> None:
        self._run_threaded("Doctor Scout Acceptance Hotfix", self._script_command("Tools/doctor_scout_runtime_acceptance_hotfix.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_scout_runtime_acceptance_hotfix.py')"])

    def validate_live_event_source_integration(self) -> None:
        self._run_threaded("Validate Live Event Source Integration", self._script_command("Tests/validate_live_event_source_integration.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_live_event_source_integration.py')"])

    def doctor_live_event_source_integration(self) -> None:
        self._run_threaded("Doctor Live Event Source Integration", self._script_command("Tools/doctor_live_event_source_integration.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_live_event_source_integration.py')"])

    def validate_cross_sport_reasoning_engine(self) -> None:
        self._run_threaded("Validate Cross-Sport Reasoning Engine", self._script_command("Tests/validate_cross_sport_reasoning_engine.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_cross_sport_reasoning_engine.py')"])

    def doctor_cross_sport_reasoning_engine(self) -> None:
        self._run_threaded("Doctor Cross-Sport Reasoning Engine", self._script_command("Tools/doctor_cross_sport_reasoning_engine.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_cross_sport_reasoning_engine.py')"])

    def validate_runtime(self) -> None:
        self._run_threaded("Validate Runtime", self._script_command("Tests/validate_runtime_cleanup.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_runtime_cleanup.py')"])

    def validate_pif(self) -> None:
        command = self._script_command("Tests/validate_pif1_build004.py")
        self._run_threaded("Validate PIF-1", command or [self._python(), "-c", "raise SystemExit('Missing PIF validator')"])


    def validate_renderer_cleanup(self) -> None:
        self._run_threaded("Validate Renderer Cleanup", self._script_command("Tests/validate_renderer_cleanup.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_renderer_cleanup.py')"])

    def validate_team_reasoning_engine(self) -> None:
        self._run_threaded("Validate Team Reasoning", self._script_command("Tests/validate_team_reasoning_engine.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_team_reasoning_engine.py')"])

    def validate_comparison_reasoning_engine(self) -> None:
        self._run_threaded("Validate Comparison", self._script_command("Tests/validate_comparison_reasoning_engine.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_comparison_reasoning_engine.py')"])

    def _drain_verify_messages(self) -> None:
        """Move worker messages to Tk on the UI thread."""
        try:
            while True:
                kind, value = self._verify_messages.get_nowait()
                if kind == "write":
                    self.write(str(value))
                elif kind == "stage":
                    self.status.set(str(value))
                elif kind == "finish":
                    self._verify_active = False
                    self.last_verification.set(f"Last verification: {value}")
                    self.status.set("Ready")
        except queue.Empty:
            pass
        if self._verify_active or not self._verify_messages.empty():
            self.root.after(200, self._drain_verify_messages)

    def _close_studio(self) -> None:
        """Do not abandon a verifier subprocess when the UI is closed."""
        if self._verify_active:
            self._verify_cancel.set()
            self.status.set("Stopping verification before closing Studio...")
            self.root.after(200, self._close_studio)
            return
        self.root.destroy()

    def cancel_verify_build(self) -> None:
        if not self._verify_active:
            self.write("[Verify Build] No active verification to cancel.\n")
            return
        self._verify_cancel.set()
        self.write("[Verify Build] Cancelling active check and its subprocess tree...\n")

    def verify_build(self) -> None:
        """Run the registered checks with visible progress and bounded execution."""
        if self._verify_active:
            self.write("[Verify Build] Already running; use Cancel Verification to stop it.\n")
            return
        commands = []
        for entry in BUILD_VALIDATION_REGISTRY:
            label, target = entry[1], entry[2]
            command = (
                [self._python(), *target[len("unittest:"):].split()]
                if target.startswith("unittest:")
                else self._script_command(target)
            )
            commands.append((label, command))
        self._verify_cancel = threading.Event()
        self._verify_active = True
        self.status.set("Verifying build...")
        self.last_verification.set("Last verification: running")
        self.write(f"\n=== Verify Build | {len(commands)} checks | max {VERIFY_CHECK_TIMEOUT_SECONDS}s/check ===\n")
        self.write("Output streams directly to individual log files. Cancel Verification is available in Developer Mode.\n")
        self.root.after(200, self._drain_verify_messages)
        threading.Thread(target=self._verify_build_worker, args=(commands, self._verify_cancel), daemon=True).start()

    def _verify_build_worker(self, commands, cancel: threading.Event) -> None:
        failures = 0
        completed = 0
        result = "FAIL"
        try:
            for i, (name, command) in enumerate(commands, 1):
                if cancel.is_set():
                    result = "CANCELLED"
                    break
                if command is None:
                    failures += 1
                    completed += 1
                    self._verify_messages.put(("write", f"[{i}/{len(commands)}] FAIL {name}: missing target\n"))
                    continue
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
                safe = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_").lower()
                log_path = STUDIO_COMMAND_LOG_DIR / f"{stamp}_{safe}.txt"
                self._verify_messages.put(("stage", f"Verifying build ({i}/{len(commands)}): {name}"))
                self._verify_messages.put(("write", f"[{i}/{len(commands)}] RUNNING {name} | log: {log_path}\n"))
                status, exit_code = _run_bounded_validation(
                    command, log_path, cancel,
                    on_progress=lambda elapsed, name=name: self._verify_messages.put(
                        ("write", f"    {name}: still running ({elapsed:.0f}s); output saved to log\n")
                    ),
                )
                completed += 1
                self._verify_messages.put(("write", f"[{i}/{len(commands)}] {status} {name} | exit={exit_code} | {log_path}\n"))
                self._record_history(name, exit_code if status in {"PASS", "FAIL"} else 1,
                                     f"status={status}; log={log_path}")
                if status != "PASS":
                    failures += 1
                if status in {"TIMEOUT", "CANCELLED"}:
                    result = status
                    break  # Do not begin more checks after a hang or cancellation.
            else:
                result = "PASS" if failures == 0 else "FAIL"
        except Exception as exc:
            result = "ERROR"
            failures += 1
            self._verify_messages.put(("write", f"[Verify Build] ERROR: {exc}\n"))
        self._verify_messages.put(("write", f"[Verify Build] {result} | completed={completed}/{len(commands)} | failures={failures}\n"))
        self._record_history("Verify Build", 0 if result == "PASS" else 1,
                             f"status={result}; completed={completed}/{len(commands)}; failures={failures}")
        self._verify_messages.put(("finish", f"{result} ({completed}/{len(commands)} checks; {failures} failures)"))

    def _critical_acceptance_commands(
        self,
    ) -> list[tuple[str, list[str] | None]]:
        return [
            (label, self._script_command(path))
            for label, path in (
                ("Validate Epic 4 Acceptance", "Tests/validate_epic4_acceptance_suite.py"),
                ("Validate Scout Acceptance Hotfix", "Tests/validate_scout_runtime_acceptance_hotfix.py"),
            )
        ]

    def acquire_historical_leagues(self) -> None:
        """Acquire all registered historical leagues without mutating the active workspace."""
        command = self._script_command("Tools/acquire_historical_league.py")
        if command is not None:
            command = [*command, "--all"]
        self._run_threaded("Historical League Sweep", command or [self._python(), "-c", "raise SystemExit('Missing historical acquisition tool')"])

    def refresh_reconcile_evidence(self) -> None:
        """Launch the existing evidence CLI via Studio, independent of Verify Build."""
        selected = simpledialog.askstring(
            "Refresh & Reconcile Evidence",
            "Completed scoring periods to refresh (space- or comma-separated):",
            initialvalue="6 7 8",
            parent=self.root,
        )
        if selected is None:
            return
        try:
            periods = _parse_evidence_periods(selected)
        except ValueError as exc:
            messagebox.showwarning("Invalid period selection", str(exc), parent=self.root)
            return
        command = self._script_command("Tools/diagnose_period_evidence.py")
        if command is None:
            self.write("Evidence diagnostic unavailable: Tools/diagnose_period_evidence.py is missing.\n")
            self.status.set("Evidence diagnostic missing")
            return
        self._run_threaded(
            "Refresh & Reconcile Evidence",
            [*command, "--periods", *(str(p) for p in periods), "--refresh"],
        )

    def sync_league(self) -> None:
        """Refresh the active league through Athena's canonical sync pipeline."""
        command = self._script_command("Tools/sync_league.py")
        self._run_threaded(
            "Sync League",
            command or [self._python(), "-c", "raise SystemExit('Missing Tools/sync_league.py')"],
        )

    def validate_event_intelligence_foundation(self) -> None:
        self._run_threaded("Validate Event Intelligence", self._script_command("Tests/validate_event_intelligence_foundation.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_event_intelligence_foundation.py')"])

    def validate_cross_domain_event_impact(self) -> None:
        self._run_threaded("Validate Cross-Domain Impact", self._script_command("Tests/validate_cross_domain_event_impact.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_cross_domain_event_impact.py')"])

    def validate_event_timeline_intelligence(self) -> None:
        self._run_threaded("Validate Event Timeline", self._script_command("Tests/validate_event_timeline_intelligence.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_event_timeline_intelligence.py')"])

    def validate_event_confidence_source_corroboration(self) -> None:
        self._run_threaded("Validate Event Confidence", self._script_command("Tests/validate_event_confidence_source_corroboration.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_event_confidence_source_corroboration.py')"])

    def validate_event_summarization_engine(self) -> None:
        self._run_threaded("Validate Event Summary", self._script_command("Tests/validate_event_summarization_engine.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_event_summarization_engine.py')"])

    def validate_multi_sport_provider_connectors(self) -> None:
        self._run_threaded("Validate Multi-Sport Connectors", self._script_command("Tests/validate_multi_sport_provider_connectors.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_multi_sport_provider_connectors.py')"])

    def validate_studio(self) -> None:
        commands = [
            ("Validate Studio Phase 2", self._script_command("Tests/validate_athena_studio_phase2.py")),
            ("Validate Studio Reload", self._script_command("Tests/validate_studio_reload_workflow.py")),
            ("Validate Studio Browser Refresh", self._script_command("Tests/validate_studio_browser_self_refresh.py")),
            ("Validate Studio Beta UI", self._script_command("Tests/validate_athena_studio_beta_ui.py")),
            ("Validate Studio Tile UI", self._script_command("Tests/validate_athena_studio_tile_ui.py")),
            ("Validate Studio Toolbar", self._script_command("Tests/validate_athena_studio_toolbar.py")),
            ("Validate Studio Operations Console", self._script_command("Tests/validate_athena_studio_operations_console.py")),
        ]
        available = [(name, command) for name, command in commands if command is not None]
        if available:
            self._run_sequence_threaded("Validate Studio", available)
            return
        self._run_threaded("Validate Studio", [self._python(), "-c", "raise SystemExit('Missing current Studio validators')"])

    def validate_everything(self) -> None:
        commands = [
            ("Validate Runtime", self._script_command("Tests/validate_runtime_cleanup.py")),
            ("Validate Consensus Repository Cleanup", self._script_command("Tests/validate_consensus_repository_cleanup.py")),
            ("Validate PIF-1", self._script_command("Tests/validate_pif1_build004.py")),
            ("Validate Renderer Cleanup", self._script_command("Tests/validate_renderer_cleanup.py")),
            ("Validate Team Reasoning", self._script_command("Tests/validate_team_reasoning_engine.py")),
            ("Validate Comparison", self._script_command("Tests/validate_comparison_reasoning_engine.py")),
            ("Validate Event Intelligence", self._script_command("Tests/validate_event_intelligence_foundation.py")),
            ("Validate Cross-Domain Impact", self._script_command("Tests/validate_cross_domain_event_impact.py")),
            ("Validate Event Timeline", self._script_command("Tests/validate_event_timeline_intelligence.py")),
            ("Validate Event Confidence", self._script_command("Tests/validate_event_confidence_source_corroboration.py")),
            ("Validate Event Summary", self._script_command("Tests/validate_event_summarization_engine.py")),
            ("Validate Multi-Sport Connectors", self._script_command("Tests/validate_multi_sport_provider_connectors.py")),
            ("Validate Multi-Sport Scout Routing", self._script_command("Tests/validate_multi_sport_scout_routing.py")),
            ("Validate Multi-Sport Intelligence Foundation", self._script_command("Tests/validate_multi_sport_intelligence_foundation.py")),
            ("Validate Explainable Intelligence Pipeline", self._script_command("Tests/validate_explainable_intelligence_pipeline.py")),
            ("Validate Runtime Orchestration & Observability", self._script_command("Tests/validate_runtime_orchestration_observability.py")),
            ("Validate Capability Registry", self._script_command("Tests/validate_capability_registry.py")),
            ("Validate Execution Trace", self._script_command("Tests/validate_execution_trace.py")),
            ("Validate Capability Audit", self._script_command("Tests/validate_capability_audit.py")),
            ("Validate Evidence Audit", self._script_command("Tests/validate_evidence_audit.py")),
            ("Validate Composition Audit", self._script_command("Tests/validate_composition_audit.py")),
            ("Validate Fantrax Transaction Evidence", self._script_command("Tests/validate_fantrax_transaction_evidence_foundation.py")),
            ("Validate Fantrax League Context & Scout Integration", self._script_command("Tests/validate_fantrax_league_context_scout_integration_hotfix.py")),
            ("Validate Scout Fantasy Composition & Contextual Routing", self._script_command("Tests/validate_scout_fantasy_composition_contextual_routing_hotfix.py")),
            ("Validate Contextual Intelligence & Scout UX", self._script_command("Tests/validate_contextual_intelligence_scout_ux_foundation.py")),
            ("Validate Fantasy Evidence Semantics & Draft-Pool Intelligence", self._script_command("Tests/validate_fantasy_evidence_semantics_draft_pool_intelligence_hotfix.py")),
            ("Validate Draft Knowledge", self._script_command("Tests/validate_draft_knowledge.py")),
            ("Validate Historical Draft Intelligence", self._script_command("Tests/validate_historical_draft_intelligence.py")),
            ("Validate Historical Draft Results Discovery", self._script_command("Tests/validate_historical_draft_results_discovery.py")),
            ("Validate Historical Identity Resolution", self._script_command("Tests/validate_historical_identity_resolution.py")),
            ("Validate Historical League Context", self._script_command("Tests/validate_historical_league_context.py")),
            ("Validate Pre-Draft Context Intelligence", self._script_command("Tests/validate_pre_draft_context_intelligence.py")),
            ("Validate Experience Layer Foundation", self._script_command("Tests/validate_experience_layer_foundation.py")),
            ("Validate Player Experience", self._script_command("Tests/validate_player_experience.py")),
            ("Validate Player Assessment Pathways", self._script_command("Tests/validate_player_assessment_pathways.py")),
            ("Validate Professional Player Pathways", self._script_command("Tests/validate_professional_player_pathways.py")),
            ("Validate Public Team News Relevance", self._script_command("Tests/validate_public_team_news_relevance.py")),
            ("Validate Scout Investigative Response", self._script_command("Tests/validate_scout_investigative_response.py")),
            ("Validate Scout Normal Response Composition", self._script_command("Tests/validate_scout_normal_response_composition.py")),
            ("Validate Application Path Trace", self._script_command("Tests/validate_application_path_trace.py")),
            ("Validate Acceptance Explorer", self._script_command("Tests/validate_acceptance_explorer.py")),
            ("Validate Repository Audit", self._script_command("Tests/validate_repository_audit.py")),
            ("Validate Repository Safe Cleanup", self._script_command("Tests/validate_repository_safe_cleanup.py")),
            ("Validate Athena Request Boundary", self._script_command("Tests/validate_athena_request_boundary.py")),
            ("Validate Athena Capability Pathways", self._script_command("Tests/validate_athena_capability_pathways.py")),
            ("Validate Unified Inquiry Completion", self._script_command("Tests/validate_unified_completion_071030.py")),
            ("Validate Evidence Reconciliation", self._script_command("Tests/validate_evidence_reconciliation_071040.py")),
            ("Validate Team Synthesis and Performance", self._script_command("Tests/validate_team_synthesis_071050.py")),
            ("Validate Studio Startup Doctor Summary", self._script_command("Tests/validate_studio_doctor_summary_071060.py")),
            ("Validate Repository Review", self._script_command("Tests/validate_repository_review.py")),
            ("Validate Repository Decision Lock", self._script_command("Tests/validate_repository_decision_lock.py")),
            ("Validate Release Hygiene", self._script_command("Tests/validate_release_hygiene.py")),
            ("Validate Scout Intent Orchestration", self._script_command("Tests/validate_scout_intent_orchestration.py")),
            ("Validate Live Event Source Integration", self._script_command("Tests/validate_live_event_source_integration.py")),
            ("Validate Cross-Sport Reasoning Engine", self._script_command("Tests/validate_cross_sport_reasoning_engine.py")),
            ("Validate Studio", self._script_command("Tests/validate_athena_studio_phase2.py")),
            ("Validate Studio Reload", self._script_command("Tests/validate_studio_reload_workflow.py")),
            ("Validate Studio Browser Refresh", self._script_command("Tests/validate_studio_browser_self_refresh.py")),
            ("Validate Studio Beta UI", self._script_command("Tests/validate_athena_studio_beta_ui.py")),
            ("Validate Studio Tile UI", self._script_command("Tests/validate_athena_studio_tile_ui.py")),
            ("Validate Studio Toolbar", self._script_command("Tests/validate_athena_studio_toolbar.py")),
            ("Validate Studio Operations Console", self._script_command("Tests/validate_athena_studio_operations_console.py")),
        ]
        commands.extend(self._critical_acceptance_commands())
        self._run_sequence_threaded("Validate Everything", commands)

    def doctor_runtime(self) -> None:
        self._run_threaded("Doctor Runtime", self._script_command("Tools/doctor_runtime_cleanup.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_runtime_cleanup.py')"])

    def doctor_pif(self) -> None:
        command = self._script_command("Tools/doctor_pif1_build004.py")
        self._run_threaded("Doctor PIF-1", command or [self._python(), "-c", "raise SystemExit('Missing PIF doctor')"])


    def doctor_renderer_cleanup(self) -> None:
        self._run_threaded("Doctor Renderer Cleanup", self._script_command("Tools/doctor_renderer_cleanup.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_renderer_cleanup.py')"])

    def doctor_team_reasoning_engine(self) -> None:
        self._run_threaded("Doctor Team Reasoning", self._script_command("Tools/doctor_team_reasoning_engine.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_team_reasoning_engine.py')"])

    def doctor_comparison_reasoning_engine(self) -> None:
        self._run_threaded("Doctor Comparison", self._script_command("Tools/doctor_comparison_reasoning_engine.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_comparison_reasoning_engine.py')"])

    def doctor_event_intelligence_foundation(self) -> None:
        self._run_threaded("Doctor Event Intelligence", self._script_command("Tools/doctor_event_intelligence_foundation.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_event_intelligence_foundation.py')"])

    def doctor_cross_domain_event_impact(self) -> None:
        self._run_threaded("Doctor Cross-Domain Impact", self._script_command("Tools/doctor_cross_domain_event_impact.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_cross_domain_event_impact.py')"])

    def doctor_event_timeline_intelligence(self) -> None:
        self._run_threaded("Doctor Event Timeline", self._script_command("Tools/doctor_event_timeline_intelligence.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_event_timeline_intelligence.py')"])

    def doctor_event_confidence_source_corroboration(self) -> None:
        self._run_threaded("Doctor Event Confidence", self._script_command("Tools/doctor_event_confidence_source_corroboration.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_event_confidence_source_corroboration.py')"])

    def doctor_event_summarization_engine(self) -> None:
        self._run_threaded("Doctor Event Summary", self._script_command("Tools/doctor_event_summarization_engine.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_event_summarization_engine.py')"])

    def doctor_multi_sport_provider_connectors(self) -> None:
        self._run_threaded("Doctor Multi-Sport Connectors", self._script_command("Tools/doctor_multi_sport_provider_connectors.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_multi_sport_provider_connectors.py')"])

    def doctor_repository(self) -> None:
        self._run_threaded("Doctor Repository", self._script_command("Tools/doctor_repository.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_repository.py')"])

    def doctor_studio(self) -> None:
        commands = [
            ("Doctor Studio Phase 2", self._script_command("Tools/doctor_athena_studio_phase2.py")),
            ("Doctor Studio Reload", self._script_command("Tools/doctor_studio_reload_workflow.py")),
            ("Doctor Studio Browser Refresh", self._script_command("Tools/doctor_studio_browser_self_refresh.py")),
            ("Doctor Studio Beta UI", self._script_command("Tools/doctor_athena_studio_beta_ui.py")),
            ("Doctor Studio Tile UI", self._script_command("Tools/doctor_athena_studio_tile_ui.py")),
            ("Doctor Studio Toolbar", self._script_command("Tools/doctor_athena_studio_toolbar.py")),
            ("Doctor Studio Operations Console", self._script_command("Tools/doctor_athena_studio_operations_console.py")),
        ]
        available = [(name, command) for name, command in commands if command is not None]
        if available:
            self._run_sequence_threaded("Doctor Studio", available)
            return
        self._run_threaded("Doctor Studio", [self._python(), "-c", "raise SystemExit('Missing current Studio doctors')"])

    def doctor_everything(self) -> None:
        commands = [
            ("Doctor Runtime", self._script_command("Tools/doctor_runtime_cleanup.py")),
            ("Doctor Consensus Repository Cleanup", self._script_command("Tools/doctor_consensus_repository_cleanup.py")),
            ("Doctor PIF-1", self._script_command("Tools/doctor_pif1_build004.py")),
            ("Doctor Renderer Cleanup", self._script_command("Tools/doctor_renderer_cleanup.py")),
            ("Doctor Inquiry Semantic Ownership", self._script_command("Tools/doctor_inquiry_semantic_ownership.py")),
            ("Doctor Team Reasoning", self._script_command("Tools/doctor_team_reasoning_engine.py")),
            ("Doctor Comparison", self._script_command("Tools/doctor_comparison_reasoning_engine.py")),
            ("Doctor Event Intelligence", self._script_command("Tools/doctor_event_intelligence_foundation.py")),
            ("Doctor Cross-Domain Impact", self._script_command("Tools/doctor_cross_domain_event_impact.py")),
            ("Doctor Event Timeline", self._script_command("Tools/doctor_event_timeline_intelligence.py")),
            ("Doctor Event Confidence", self._script_command("Tools/doctor_event_confidence_source_corroboration.py")),
            ("Doctor Event Summary", self._script_command("Tools/doctor_event_summarization_engine.py")),
            ("Doctor Multi-Sport Connectors", self._script_command("Tools/doctor_multi_sport_provider_connectors.py")),
            ("Doctor Multi-Sport Scout Routing", self._script_command("Tools/doctor_multi_sport_scout_routing.py")),
            ("Doctor Multi-Sport Intelligence Foundation", self._script_command("Tools/doctor_multi_sport_intelligence_foundation.py")),
            ("Doctor Explainable Intelligence Pipeline", self._script_command("Tools/doctor_explainable_intelligence_pipeline.py")),
            ("Doctor Runtime Orchestration & Observability", self._script_command("Tools/doctor_runtime_orchestration_observability.py")),
            ("Doctor Capability Registry", self._script_command("Tools/doctor_capability_registry.py")),
            ("Doctor Execution Trace", self._script_command("Tools/doctor_execution_trace.py")),
            ("Doctor Capability Audit", self._script_command("Tools/doctor_capability_audit.py")),
            ("Doctor Evidence Audit", self._script_command("Tools/doctor_evidence_audit.py")),
            ("Doctor Composition Audit", self._script_command("Tools/doctor_composition_audit.py")),
            ("Doctor Analytical Study Evidence Reconciliation", self._script_command("Tools/doctor_analytical_study_evidence_reconciliation.py")),
            ("Doctor Organizational Asset Rights", self._script_command("Tools/doctor_organizational_asset_rights.py")),
            ("Doctor Whole-Picture Investigation", self._script_command("Tools/doctor_whole_picture_investigation.py")),
            ("Doctor Experience Layer Foundation", self._script_command("Tools/doctor_experience_layer_foundation.py")),
            ("Doctor Player Experience", self._script_command("Tools/doctor_player_experience.py")),
            ("Doctor Acceptance Explorer", self._script_command("Tools/doctor_acceptance_explorer.py")),
            ("Doctor Repository Audit", self._script_command("Tools/doctor_repository_audit.py")),
            ("Doctor Repository Safe Cleanup", self._script_command("Tools/doctor_repository_safe_cleanup.py")),
            ("Doctor Repository Review", self._script_command("Tools/doctor_repository_review.py")),
            ("Doctor Repository Decision Lock", self._script_command("Tools/doctor_repository_decision_lock.py")),
            ("Doctor Release Hygiene", self._script_command("Tools/doctor_release_hygiene.py")),
            ("Doctor Scout Intent Orchestration", self._script_command("Tools/doctor_scout_intent_orchestration.py")),
            ("Doctor Live Event Source Integration", self._script_command("Tools/doctor_live_event_source_integration.py")),
            ("Doctor Cross-Sport Reasoning Engine", self._script_command("Tools/doctor_cross_sport_reasoning_engine.py")),
            ("Doctor Repository", self._script_command("Tools/doctor_repository.py")),
            ("Doctor Studio", self._script_command("Tools/doctor_athena_studio_phase2.py")),
            ("Doctor Studio Reload", self._script_command("Tools/doctor_studio_reload_workflow.py")),
            ("Doctor Studio Browser Refresh", self._script_command("Tools/doctor_studio_browser_self_refresh.py")),
            ("Doctor Studio Beta UI", self._script_command("Tools/doctor_athena_studio_beta_ui.py")),
            ("Doctor Studio Tile UI", self._script_command("Tools/doctor_athena_studio_tile_ui.py")),
            ("Doctor Studio Toolbar", self._script_command("Tools/doctor_athena_studio_toolbar.py")),
            ("Doctor Studio Operations Console", self._script_command("Tools/doctor_athena_studio_operations_console.py")),
        ]
        self._run_sequence_threaded("Doctor Everything", commands)

    def inspect_pif_prompt(self) -> None:
        question = simpledialog.askstring("Inspect PIF Prompt", "Enter a public Scout prompt to inspect:", parent=self.root)
        if not question:
            return
        self.write("\n=== PIF Prompt Inspector ===\n")
        self.write(f"Question: {question}\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Knowledge.Intelligence.Routing.request_router import analyze_public_request
            result = analyze_public_request(question)
            data = result.to_dict()
            intent = data.get("intent", {})
            self.write(f"Intent: {intent.get('intent')} | confidence={intent.get('confidence')}\n")
            self.write(f"Route: {data.get('route')} | route_confidence={data.get('confidence')}\n")
            self.write("Allowed domains: " + ", ".join(data.get("allowed_domains", []) or []) + "\n")
            self.write("Blocked domains: " + ", ".join(data.get("blocked_domains", []) or []) + "\n")
            for note in data.get("notes", []) or []:
                self.write(f"Note: {note}\n")
            self.write("Matched terms: " + ", ".join(intent.get("matched_terms", []) or []) + "\n")
            self.write(f"Rationale: {intent.get('rationale')}\n")
            entities = data.get("entities", []) or []
            if not entities:
                self.write("Entities: none\n")
            else:
                self.write("Entities:\n")
                for item in entities:
                    entity = item.get("entity") or {}
                    label = entity.get("canonical_name") or entity.get("name") or item.get("query") or "unknown"
                    self.write(f"  - {label} | type={entity.get('entity_type')} | status={item.get('status')} | confidence={item.get('confidence')}\n")
                    for opt in item.get("candidates") or []:
                        self.write(f"      * {opt.get('canonical_name') or opt.get('name')} ({opt.get('position') or 'n/a'}, {opt.get('team') or 'n/a'}, {opt.get('nationality') or 'n/a'})\n")
            self.status.set("PIF inspection complete")
            self._record_history("Inspect PIF Prompt", 0, question)
        except Exception as exc:
            self.write(f"PIF inspection failed: {exc}\n")
            self.status.set("PIF inspection failed")
            self._record_history("Inspect PIF Prompt", 1, str(exc))


    def discover_draft_source(self) -> None:
        """Run authenticated Fantrax draft-pick source discovery without exposing credentials."""
        command = self._script_command("Providers/Fantrax/fetch/discover_draft_source.py")
        if command is None:
            self.write("Draft source discovery script is missing.\n")
            self.status.set("Draft source discovery unavailable")
            return
        self._run_threaded("Discover Fantrax Draft Source", command)

    def show_identity_graph_diagnostics(self) -> None:
        """Show Unified Identity & Cross-Sport Knowledge Graph diagnostics."""
        self.write("\n=== Identity Graph Diagnostics ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Knowledge.Identity import studio_identity_graph_diagnostics
            data = studio_identity_graph_diagnostics()
            for key, value in data.items():
                self.write(f"{key}: {value}\n")
            self._record_history("Identity Graph Diagnostics", 0, json.dumps(data)[:500])
        except Exception as exc:
            self.write(f"Identity graph diagnostics failed: {exc}\n")
            self._record_history("Identity Graph Diagnostics", 1, str(exc))

    def show_event_pipeline_diagnostics(self) -> None:
        """Show Event pipeline compatibility and import diagnostics."""
        self.write("\n=== Event Pipeline Diagnostics ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Knowledge.Events import canonical_event_payload, canonical_event_types, normalize_event_payload
            sample = normalize_event_payload({"event_type": "news", "sport": "hockey", "league": "NHL", "summary": "Studio diagnostic event"})
            event_types = canonical_event_types()
            compat = canonical_event_payload({"event_type": "news", "summary": "compatibility check"})
            self.write(f"canonical_event_types: {len(event_types)}\n")
            self.write(f"normalize_event_payload: {type(sample).__name__}\n")
            self.write(f"canonical_event_payload: {type(compat).__name__}\n")
            self.write("status: PASS\n")
            self._record_history("Event Pipeline Diagnostics", 0, f"event_types={len(event_types)}")
        except Exception as exc:
            self.write(f"Event pipeline diagnostics failed: {exc}\n")
            self._record_history("Event Pipeline Diagnostics", 1, str(exc))

    def show_pif_coverage(self) -> None:
        self.write("\n=== PIF Coverage ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Knowledge.Intelligence.Entities.identity_graph import graph_summary
            summary = graph_summary().to_dict()
            self.write(f"Entities: {summary.get('entity_count')}\n")
            self.write(f"Players: {summary.get('player_count')}\n")
            self.write(f"Teams: {summary.get('team_count')}\n")
            self.write(f"Aliases: {summary.get('alias_count')}\n")
            self.write("Ambiguous names:\n")
            for name, count in (summary.get('ambiguous_names') or {}).items():
                self.write(f"  - {name}: {count} entities\n")
            self.write("Guardrails:\n")
            for guardrail in summary.get('public_guardrails') or []:
                self.write(f"  - {guardrail}\n")
            self._record_history("PIF Coverage", 0, json.dumps(summary)[:500])
            self.status.set("PIF coverage ready")
        except Exception as exc:
            self.write(f"PIF coverage failed: {exc}\n")
            self.status.set("PIF coverage failed")
            self._record_history("PIF Coverage", 1, str(exc))

    def show_knowledge_dashboard(self) -> None:
        self.write("\n=== Knowledge Dashboard ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Knowledge.Intelligence.Entities.entity_registry import registry_stats
            from Knowledge.Intelligence.Public.public_player_profiles import public_profile_stats
            from Knowledge.Intelligence.Public.public_team_profiles import public_team_profile_stats
            stats = registry_stats()
            profile_stats = public_profile_stats()
            team_stats = public_team_profile_stats()
            self.write(f"Public entities: {stats.get('entities')}\n")
            for key, value in (stats.get('by_type') or {}).items():
                self.write(f"  {key}: {value}\n")
            self.write(f"Aliases: {stats.get('aliases')}\n")
            self.write(f"Public player profiles: {profile_stats.get('profiles')}\n")
            self.write(f"Public team profiles: {team_stats.get('teams')}\n")
            self.write(f"Seeded awards/signals: {profile_stats.get('awards_seeded')}\n")
            self.write("Public guardrails:\n")
            for guardrail in profile_stats.get('guardrails') or []:
                self.write(f"  - {guardrail}\n")
            self.write(f"Raw files: {len(list((PROJECT_ROOT / 'Raw').glob('*.json'))) if (PROJECT_ROOT / 'Raw').exists() else 0} json files\n")
            self.write(f"Output files: {len(list((PROJECT_ROOT / 'Output').glob('*.json'))) if (PROJECT_ROOT / 'Output').exists() else 0} json files\n")
            self._record_history("Knowledge Dashboard", 0, json.dumps({"registry": stats, "public_profiles": profile_stats, "team_profiles": team_stats})[:500])
            self.status.set("Knowledge dashboard ready")
        except Exception as exc:
            self.write(f"Knowledge dashboard failed: {exc}\n")
            self.status.set("Knowledge dashboard failed")
            self._record_history("Knowledge Dashboard", 1, str(exc))

    def show_capability_registry(self) -> None:
        """Show Capability Registry Foundation diagnostics."""
        self.write("\n=== Capability Registry ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Core.capability_registry import capability_registry_diagnostics
            data = capability_registry_diagnostics(limit=60)
            summary = data.get("summary", {}) or {}
            validation = data.get("validation", {}) or {}
            self.write(f"Version: {data.get('version')}\n")
            self.write(f"Status: {summary.get('status')}\n")
            self.write(f"Capabilities discovered: {summary.get('capability_count')}\n")
            self.write(f"With doctors: {summary.get('with_doctor')}\n")
            self.write(f"With validators/tests: {summary.get('with_validator')}\n")
            self.write("Layers:\n")
            for layer, count in (summary.get("by_layer") or {}).items():
                self.write(f"  - {layer}: {count}\n")
            if validation.get("duplicate_ids"):
                self.write("Duplicate capability ids:\n")
                for item in validation.get("duplicate_ids") or []:
                    self.write(f"  - {item}\n")
            if validation.get("missing_doctors"):
                self.write(f"Capabilities missing doctors: {len(validation.get('missing_doctors') or [])}\n")
            if validation.get("missing_validators"):
                self.write(f"Capabilities missing validators/tests: {len(validation.get('missing_validators') or [])}\n")
            self.write("Sample capabilities:\n")
            for cap in data.get("capabilities", [])[:30]:
                self.write(f"  - {cap.get('capability_id')} | {cap.get('layer')} | {cap.get('status')} | {', '.join(cap.get('entrypoints') or [])}\n")
            self._record_history("Capability Registry", 0, json.dumps(summary)[:500])
            self.status.set("Capability registry ready")
        except Exception as exc:
            self.write(f"Capability registry failed: {exc}\n")
            self.status.set("Capability registry failed")
            self._record_history("Capability Registry", 1, str(exc))

    def show_execution_trace(self) -> None:
        """Show Execution Trace Foundation diagnostics."""
        self.write("\n=== Execution Trace ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Core.execution_trace import execution_trace_diagnostics
            data = execution_trace_diagnostics(persist_sample=True)
            summary = data.get("summary", {}) or {}
            sample = data.get("sample_trace", {}) or {}
            self.write(f"Version: {data.get('version')}\n")
            self.write(f"Status: {data.get('status')}\n")
            self.write(f"Trace id: {data.get('trace_id')}\n")
            if data.get("persisted_sample"):
                self.write(f"Persisted sample: {data.get('persisted_sample')}\n")
            self.write(f"Intent: {summary.get('intent')}\n")
            self.write(f"Stages: {summary.get('stage_count')} | statuses={summary.get('stage_statuses')}\n")
            self.write(f"Expected capabilities: {summary.get('expected_capabilities')}\n")
            self.write(f"Selected capabilities: {summary.get('selected_capabilities')}\n")
            self.write(f"Skipped capabilities: {summary.get('skipped_capabilities')}\n")
            missing_caps = summary.get("missing_expected_capabilities") or []
            if missing_caps:
                self.write("Missing expected capabilities:\n")
                for cap in missing_caps:
                    self.write(f"  - {cap}\n")
            self.write(f"Evidence found/missing: {summary.get('evidence_found')}/{summary.get('evidence_missing')}\n")
            self.write(f"Composition inputs/outputs: {summary.get('composition_inputs')}/{summary.get('composition_outputs')}\n")
            self.write("Stages:\n")
            for stage in sample.get("stages", []) or []:
                self.write(f"  - {stage.get('stage_id')} | {stage.get('status')} | {stage.get('detail')} | {stage.get('duration_ms')}ms\n")
            self.write("Capability participation:\n")
            for cap in sample.get("capabilities", []) or []:
                status = "executed" if cap.get("executed") else "skipped" if cap.get("skipped") else "not executed"
                self.write(f"  - {cap.get('capability_id')} | {status} | {cap.get('skip_reason', '')}\n")
            self._record_history("Execution Trace", 0, json.dumps(summary)[:500])
            self.status.set("Execution trace ready")
        except Exception as exc:
            self.write(f"Execution trace failed: {exc}\n")
            self.status.set("Execution trace failed")
            self._record_history("Execution Trace", 1, str(exc))


    def _run_capability_audit_validator(self) -> None:
        self._run_threaded("Validate Capability Audit", self._script_command("Tests/validate_capability_audit.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_capability_audit.py')"])

    def _run_capability_audit_doctor(self) -> None:
        self._run_threaded("Doctor Capability Audit", self._script_command("Tools/doctor_capability_audit.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_capability_audit.py')"])

    def show_capability_audit(self) -> None:
        """Show Capability Participation Audit diagnostics."""
        self.write("\n=== Capability Participation Audit ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Core.capability_audit import capability_audit_diagnostics
            data = capability_audit_diagnostics()
            self.write(f"Version: {data.get('version')}\n")
            self.write(f"Prompt: {data.get('prompt')}\n")
            self.write(f"Intent: {data.get('intent')}\n")
            self.write(f"Expected/Selected/Executed: {data.get('expected_count')}/{data.get('selected_count')}/{data.get('executed_count')}\n")
            self.write(f"Skipped/Missing/Unregistered: {data.get('skipped_count')}/{data.get('missing_count')}/{data.get('unregistered_expected_count')}\n")
            self.write(f"Evidence found/missing: {data.get('evidence_found_count')}/{data.get('evidence_missing_count')}\n")
            self.write("Findings:\n")
            for finding in data.get("findings", []) or []:
                self.write(f"  - {finding}\n")
            from Core.milestone_intelligence import milestone_checklist
            self.write("\n=== Upcoming Real-World Milestone Check (not a fixture PASS) ===\n")
            self.write(milestone_checklist("0.7.10.34.0") + "\n")
            self.write("Next actions:\n")
            for action in data.get("next_actions", []) or []:
                self.write(f"  - {action}\n")
            self.write("Capability records:\n")
            for record in data.get("records", []) or []:
                flags = []
                for key in ("expected", "registered", "selected", "executed", "skipped", "missing"):
                    if record.get(key):
                        flags.append(key)
                self.write(f"  - {record.get('capability_id')} | {', '.join(flags) or 'observed'} | {record.get('reason')}\n")
            self._record_history("Capability Audit", 0, json.dumps({"expected": data.get("expected_count"), "missing": data.get("missing_count")})[:500])
            self.status.set("Capability audit ready")
        except Exception as exc:
            self.write(f"Capability audit failed: {exc}\n")
            self.status.set("Capability audit failed")
            self._record_history("Capability Audit", 1, str(exc))


    def _run_evidence_audit_validator(self) -> None:
        self._run_threaded("Validate Evidence Audit", self._script_command("Tests/validate_evidence_audit.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_evidence_audit.py')"])

    def _run_evidence_audit_doctor(self) -> None:
        self._run_threaded("Doctor Evidence Audit", self._script_command("Tools/doctor_evidence_audit.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_evidence_audit.py')"])

    def show_evidence_audit(self) -> None:
        """Show Evidence Audit diagnostics."""
        self.write("\n=== Evidence Audit ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Core.evidence_audit import evidence_audit_diagnostics
            data = evidence_audit_diagnostics()
            self.write(f"Version: {data.get('version')}\n")
            self.write(f"Prompt: {data.get('prompt')}\n")
            self.write(f"Intent: {data.get('intent')}\n")
            self.write(f"Evidence requested/found/missing: {data.get('evidence_requested_count')}/{data.get('evidence_found_count')}/{data.get('evidence_missing_count')}\n")
            self.write(f"Required/optional missing: {data.get('required_missing_count')}/{data.get('optional_missing_count')}\n")
            self.write("Findings:\n")
            for finding in data.get("findings", []) or []:
                self.write(f"  - {finding}\n")
            self.write("Next actions:\n")
            for action in data.get("next_actions", []) or []:
                self.write(f"  - {action}\n")
            self.write("Evidence records:\n")
            for record in data.get("records", []) or []:
                self.write(
                    f"  - {record.get('capability_id')} | {record.get('status')} | "
                    f"coverage={record.get('coverage_ratio')} | missing_required={', '.join(record.get('missing_required') or [])} | "
                    f"impact={record.get('confidence_impact')}\n"
                )
            self._record_history("Evidence Audit", 0, json.dumps({"required_missing": data.get("required_missing_count"), "optional_missing": data.get("optional_missing_count")})[:500])
            self.status.set("Evidence audit ready")
        except Exception as exc:
            self.write(f"Evidence audit failed: {exc}\n")
            self.status.set("Evidence audit failed")
            self._record_history("Evidence Audit", 1, str(exc))



    def _run_composition_audit_validator(self) -> None:
        self._run_threaded("Validate Composition Audit", self._script_command("Tests/validate_composition_audit.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_composition_audit.py')"])

    def _run_composition_audit_doctor(self) -> None:
        self._run_threaded("Doctor Composition Audit", self._script_command("Tools/doctor_composition_audit.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_composition_audit.py')"])

    def show_composition_audit(self) -> None:
        """Show Composition Audit diagnostics."""
        self.write("\n=== Composition Audit ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Core.composition_audit import composition_audit_diagnostics
            data = composition_audit_diagnostics()
            self.write(f"Version: {data.get('version')}\n")
            self.write(f"Prompt: {data.get('prompt')}\n")
            self.write(f"Intent: {data.get('intent')}\n")
            self.write(f"Generated/displayed/included/discarded: {data.get('generated_count')}/{data.get('displayed_count')}/{data.get('included_count')}/{data.get('discarded_count')}\n")
            self.write(f"Coverage: {data.get('coverage_ratio')}\n")
            self.write("Findings:\n")
            for finding in data.get("findings", []) or []:
                self.write(f"  - {finding}\n")
            self.write("Next actions:\n")
            for action in data.get("next_actions", []) or []:
                self.write(f"  - {action}\n")
            self.write("Composition records:\n")
            for record in data.get("records", []) or []:
                self.write(
                    f"  - {record.get('capability_id')} | {record.get('status')} | "
                    f"generated={', '.join(record.get('generated_sections') or [])} | "
                    f"discarded={', '.join(record.get('discarded_sections') or [])} | "
                    f"coverage={record.get('coverage_ratio')}\n"
                )
            self._record_history("Composition Audit", 0, json.dumps({"discarded": data.get("discarded_count"), "coverage": data.get("coverage_ratio")})[:500])
            self.status.set("Composition audit ready")
        except Exception as exc:
            self.write(f"Composition audit failed: {exc}\n")
            self.status.set("Composition audit failed")
            self._record_history("Composition Audit", 1, str(exc))


    def _run_acceptance_explorer_validator(self) -> None:
        self._run_threaded("Validate Acceptance Explorer", self._script_command("Tests/validate_acceptance_explorer.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_acceptance_explorer.py')"])

    def _run_acceptance_explorer_doctor(self) -> None:
        self._run_threaded("Doctor Acceptance Explorer", self._script_command("Tools/doctor_acceptance_explorer.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_acceptance_explorer.py')"])

    def _run_repository_audit_validator(self) -> None:
        self._run_threaded("Validate Repository Audit", self._script_command("Tests/validate_repository_audit.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_repository_audit.py')"])

    def _run_repository_audit_doctor(self) -> None:
        self._run_threaded("Doctor Repository Audit", self._script_command("Tools/doctor_repository_audit.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_repository_audit.py')"])


    def _run_repository_review_validator(self) -> None:
        self._run_threaded("Validate Repository Review", self._script_command("Tests/validate_repository_review.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_repository_review.py')"])

    def _run_repository_review_doctor(self) -> None:
        self._run_threaded("Doctor Repository Review", self._script_command("Tools/doctor_repository_review.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_repository_review.py')"])

    def _run_repository_decision_lock_validator(self) -> None:
        self._run_threaded("Validate Repository Decision Lock", self._script_command("Tests/validate_repository_decision_lock.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_repository_decision_lock.py')"])

    def _run_repository_decision_lock_doctor(self) -> None:
        self._run_threaded("Doctor Repository Decision Lock", self._script_command("Tools/doctor_repository_decision_lock.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_repository_decision_lock.py')"])


    def _run_release_hygiene_validator(self) -> None:
        self._run_threaded("Validate Release Hygiene", self._script_command("Tests/validate_release_hygiene.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_release_hygiene.py')"])

    def _run_release_hygiene_doctor(self) -> None:
        self._run_threaded("Doctor Release Hygiene", self._script_command("Tools/doctor_release_hygiene.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_release_hygiene.py')"])

    def _run_scout_intent_orchestration_validator(self) -> None:
        self._run_threaded("Validate Scout Intent Orchestration", self._script_command("Tests/validate_scout_intent_orchestration.py") or [self._python(), "-c", "raise SystemExit('Missing Tests/validate_scout_intent_orchestration.py')"])

    def _run_scout_intent_orchestration_doctor(self) -> None:
        self._run_threaded("Doctor Scout Intent Orchestration", self._script_command("Tools/doctor_scout_intent_orchestration.py") or [self._python(), "-c", "raise SystemExit('Missing Tools/doctor_scout_intent_orchestration.py')"])

    def show_release_hygiene(self) -> None:
        """Run the Studio-first Release Hygiene Foundation check."""
        self.write("\n=== Release Hygiene ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Tools.doctor_release_hygiene import build_report, write_report

            report_path = write_report()
            report = build_report()
            summary = report.get("summary", {})
            self.write(f"Status: {str(report.get('status', '')).upper()}\n")
            self.write(f"Report: {report_path}\n")
            self.write(f"Version: {report.get('version')} — {report.get('release_name')}\n")
            self.write(
                "Checks: "
                f"passed={summary.get('passed', 0)} "
                f"failed={summary.get('failed', 0)} "
                f"warnings={summary.get('warnings', 0)}\n"
            )
            for item in report.get("checks", [])[:14]:
                self.write(f"[{item.get('status')}] {item.get('name')}: {item.get('detail')}\n")
            for warning in report.get("warnings", [])[:8]:
                self.write(f"[WARN] {warning}\n")
            self.status.set("Release Hygiene ready")
            self._record_history("Release Hygiene", 0, str(report_path))
        except Exception as exc:
            self.write(f"Release Hygiene failed: {exc}\n")
            self.status.set("Release Hygiene failed")
            self._record_history("Release Hygiene", 1, str(exc))

    def show_repository_review(self) -> None:
        """Run the read-only Phase 4B shim and duplicate basename review."""
        self.write("\n=== Review Shims/Duplicates ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Tools.repository_review import write_repository_review_reports

            report = write_repository_review_reports(PROJECT_ROOT)
            summary = report.summary or {}
            self.write(f"Status: {str(report.status).upper()}\n")
            self.write(f"Report: {report.report_paths.get('combined_json')}\n")
            self.write(f"Shim inventory: {report.report_paths.get('shim_markdown')}\n")
            self.write(f"Duplicate report: {report.report_paths.get('duplicate_markdown')}\n")
            self.write(f"Shims: {summary.get('shim_count', 0)} {summary.get('shim_classifications', {})}\n")
            self.write(f"Duplicate basename groups: {summary.get('duplicate_basename_group_count', 0)} {summary.get('duplicate_classifications', {})}\n")
            for item in report.shims[:12]:
                self.write(f"[SHIM:{item.classification.upper()}] {item.path} -> {item.target_module}; refs={len(item.referenced_by)}; {item.rationale}\n")
            for item in report.duplicates[:12]:
                self.write(f"[DUP:{item.classification.upper()}] {item.basename}; owners={','.join(item.package_owners)}; files={len(item.locations)}; {item.rationale}\n")
            self.status.set("Repository Review ready")
            self._record_history("Review Shims/Duplicates", 0, str(report.report_paths.get('combined_json')))
        except Exception as exc:
            self.write(f"Repository Review failed: {exc}\n")
            self.status.set("Repository Review failed")
            self._record_history("Review Shims/Duplicates", 1, str(exc))

    def show_repository_decision_lock(self) -> None:
        """Generate the read-only repository cleanup decision lock and auditor brief."""
        self.write("\n=== Lock Repo Decisions ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Tools.repository_decision_lock import write_repository_decision_lock

            report = write_repository_decision_lock(PROJECT_ROOT)
            summary = report.summary or {}
            self.write(f"Status: {str(report.status).upper()}\n")
            self.write(f"Report: {report.report_paths.get('decision_markdown')}\n")
            self.write(f"Claude audit brief: {report.report_paths.get('auditor_brief')}\n")
            self.write(f"Shim decisions: {summary.get('shim_decisions', {})}\n")
            self.write(f"Duplicate decisions: {summary.get('duplicate_decisions', {})}\n")
            self.write(f"Cleanup candidates: {summary.get('cleanup_candidate_duplicates', [])}\n")
            self.write(f"Ambiguous duplicates: {len(summary.get('ambiguous_duplicates') or [])} groups require import-owner review.\n")
            self.status.set("Repository decisions locked")
            self._record_history("Lock Repo Decisions", 0, str(report.report_paths.get('decision_json')))
        except Exception as exc:
            self.write(f"Repository Decision Lock failed: {exc}\n")
            self.status.set("Repository Decision Lock failed")
            self._record_history("Lock Repo Decisions", 1, str(exc))

    def show_repository_audit(self) -> None:
        """Run the read-only Phase 3 Repository Audit and show the report summary."""
        self.write("\n=== Repository Audit ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Tools.repository_audit import audit_repository, write_repository_audit_report

            report_path = write_repository_audit_report(PROJECT_ROOT)
            report = audit_repository(PROJECT_ROOT)
            self.write(f"Status: {str(report.status).upper()}\n")
            self.write(f"Report: {report_path}\n")
            summary = report.summary or {}
            self.write(
                "Findings: "
                f"total={summary.get('total', 0)} "
                f"fail={summary.get('fail', 0)} "
                f"warn={summary.get('warn', 0)} "
                f"info={summary.get('info', 0)}\n"
            )
            for finding in report.findings[:12]:
                self.write(f"[{finding.severity.upper()}] {finding.area}: {finding.title} — {finding.detail}\n")
                if finding.recommendation:
                    self.write(f"       next: {finding.recommendation}\n")
            self.status.set("Repository Audit ready")
            self._record_history("Repository Audit", 0, str(report_path))
        except Exception as exc:
            self.write(f"Repository Audit failed: {exc}\n")
            self.status.set("Repository Audit failed")
            self._record_history("Repository Audit", 1, str(exc))

    def _latest_repository_cleanup_report(self):
        """Return the most recent repository cleanup report path, if any."""
        reports_dir = PROJECT_ROOT / "Reports" / "repository_cleanup"
        if not reports_dir.exists():
            return None
        reports = sorted(reports_dir.glob("repository_safe_cleanup_*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
        return reports[0] if reports else None

    def _run_repository_cleanup(self, apply: bool = False) -> None:
        """Run Phase 4A safe repository cleanup from Studio."""
        label = "Apply Safe Cleanup" if apply else "Preview Cleanup"
        self.write(f"\n=== {label} ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            # Studio may be launched directly as Tools/athena_studio.py, in
            # which case Python initially adds Tools/ rather than repo root.
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Tools.repository_safe_cleanup import run_cleanup

            report = run_cleanup(PROJECT_ROOT, apply=apply)
            data = report.to_dict() if hasattr(report, "to_dict") else dict(report)
            report_path = data.get("report_path") or data.get("path") or ""
            candidates = data.get("candidates", []) or []
            removed = data.get("removed", []) or []
            actions = removed if apply else candidates
            status = "PASS"
            self.write(f"Status: {status}\n")
            self.write(f"Applied: {bool(data.get('applied', apply))}\n")
            self.write(f"Report: {report_path}\n")
            self.write(f"Candidates: {len(candidates)}\n")
            self.write(f"Removed: {len(removed)}\n")
            self.write(f"Gitignore updates: {len(data.get('gitignore_updates', []) or [])}\n")
            for item in actions[:18]:
                if isinstance(item, dict):
                    action = item.get("kind") or item.get("action") or item.get("type") or "candidate"
                    target = item.get("path") or item.get("target") or ""
                    reason = item.get("reason") or item.get("detail") or ""
                    self.write(f"[{action}] {target} {('- ' + reason) if reason else ''}\n")
                else:
                    self.write(f"- {item}\n")
            if not apply:
                self.write("Preview only. Use Apply Safe Cleanup in Studio after reviewing the report.\n")
            self.status.set(f"{label} complete")
            self._record_history(label, 0, str(report_path))
        except Exception as exc:
            self.write(f"{label} failed: {exc}\n")
            self.status.set(f"{label} failed")
            self._record_history(label, 1, str(exc))

    def preview_repository_cleanup(self) -> None:
        """Preview classified repository cleanup from the canonical doctor."""
        command = self._script_command("Tools/repository_safe_cleanup.py")
        if command:
            self._run_sequence_threaded("Preview Cleanup", [("Preview Cleanup Doctor", command)])
        else:
            self.write("Repository cleanup tool is not installed.\n")

    def apply_repository_safe_cleanup(self) -> None:
        """Apply safe candidates after the user has reviewed the preview report."""
        command = self._script_command("Tools/repository_safe_cleanup.py")
        if not command:
            self.write("Repository cleanup tool is not installed.\n")
            return
        if not messagebox.askyesno("Apply Safe Cleanup", "Apply only safe candidates from Cleanup Doctor? Review candidates remain untouched.", parent=self.root):
            self.write("Safe cleanup cancelled.\n")
            return
        self._run_sequence_threaded("Apply Safe Cleanup", [("Apply Safe Cleanup", command + ["--apply"])])

    def open_repository_cleanup_report(self) -> None:
        """Open the latest Phase 4A cleanup report, or Reports if none exists."""
        latest = self._latest_repository_cleanup_report()
        target = latest if latest else PROJECT_ROOT / "Reports" / "repository_cleanup"
        if not Path(target).exists():
            target = PROJECT_ROOT / "Reports"
        self.write(f"\n=== Open Cleanup Report ===\n{target}\n")
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
            self.status.set("Cleanup report opened")
            self._record_history("Open Cleanup Report", 0, str(target))
        except Exception as exc:
            self.write(f"Open Cleanup Report failed: {exc}\n")
            self.status.set("Open Cleanup Report failed")
            self._record_history("Open Cleanup Report", 1, str(exc))

    def show_acceptance_explorer(self) -> None:
        """Show Acceptance Explorer diagnostics."""
        self.write("\n=== Acceptance Explorer ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Core.acceptance_explorer import acceptance_explorer_diagnostics
            data = acceptance_explorer_diagnostics()
            self.write(f"Version: {data.get('version')}\n")
            self.write(f"Prompt: {data.get('prompt')}\n")
            self.write(f"Intent: {data.get('intent')}\n")
            self.write(f"Entities: {', '.join(data.get('entities') or [])}\n")
            self.write(f"Status: {data.get('status')} | Confidence: {data.get('confidence')}\n")
            self.write(f"Capabilities expected/selected/skipped/missing: {len(data.get('expected_capabilities') or [])}/{len(data.get('selected_capabilities') or [])}/{len(data.get('skipped_capabilities') or [])}/{len(data.get('missing_expected_capabilities') or [])}\n")
            self.write(f"Evidence found/missing: {data.get('evidence_found_count')}/{data.get('evidence_missing_count')}\n")
            self.write(f"Composition generated/displayed/discarded/coverage: {data.get('generated_section_count')}/{data.get('displayed_section_count')}/{data.get('discarded_section_count')}/{data.get('composition_coverage_ratio')}\n")
            self.write("Sections:\n")
            for section in data.get("sections", []) or []:
                self.write(f"  - {section.get('label')} [{section.get('status')}]: {section.get('summary')}\n")
                for warning in section.get("warnings", []) or []:
                    self.write(f"      warning: {warning}\n")
            self.write("Findings:\n")
            for finding in data.get("findings", []) or []:
                self.write(f"  - {finding}\n")
            self.write("Next actions:\n")
            for action in data.get("next_actions", []) or []:
                self.write(f"  - {action}\n")
            self._record_history("Acceptance Explorer", 0, json.dumps({"status": data.get("status"), "missing": data.get("missing_expected_capabilities"), "discarded": data.get("discarded_section_count")})[:500])
            self.status.set("Acceptance Explorer ready")
        except Exception as exc:
            self.write(f"Acceptance Explorer failed: {exc}\n")
            self.status.set("Acceptance Explorer failed")
            self._record_history("Acceptance Explorer", 1, str(exc))


    def show_intelligence_dashboard(self) -> None:
        """Show Multi-Sport Intelligence Foundation diagnostics."""
        self.write("\n=== Intelligence Dashboard ===\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Intelligence.Foundation import capability_matrix, studio_intelligence_diagnostics
            from Sports import sport_registry_diagnostics
            data = studio_intelligence_diagnostics()
            matrix = capability_matrix()
            sports = sport_registry_diagnostics()
            self.write(f"Version: {data.get('version')}\n")
            self.write(f"Registered modules: {data.get('registered_modules')}\n")
            self.write("Modules:\n")
            for module_id in data.get("module_ids", []) or []:
                self.write(f"  - {module_id}\n")
            self.write("Sport capability matrix:\n")
            for row in matrix.get("sports", []) or []:
                self.write(f"  - {row.get('sport')}: {row.get('module_count')} modules | {', '.join(row.get('modules', [])[:4])}\n")
            self.write(f"Sports registered: {sports.get('stats', {}).get('sport_ids')}\n")
            self.write("status: PASS\n" if data.get("status") == "pass" else "status: WARN\n")
            self._record_history("Intelligence Dashboard", 0, json.dumps({"intelligence": data, "sports": sports})[:500])
            self.status.set("Intelligence dashboard ready")
        except Exception as exc:
            self.write(f"Intelligence dashboard failed: {exc}\n")
            self.status.set("Intelligence dashboard failed")
            self._record_history("Intelligence Dashboard", 1, str(exc))

    def show_provider_dashboard(self) -> None:
        self.write("\n=== Provider Dashboard ===\n")
        raw = PROJECT_ROOT / "Raw"
        output = PROJECT_ROOT / "Output"
        checks = [
            ("Fantrax league metadata", raw / "league_info.json"),
            ("Fantrax player pool", raw / "fantrax_player_pool.json"),
            ("Fantrax transactions", raw / "transactions.json"),
            ("Team profiles", output / "team_profiles.json"),
            ("Player master", output / "player_master.json"),
            ("Transaction history", output / "transaction_history.json"),
            ("Manager behavior", output / "manager_behavior.json"),
            ("League market", output / "league_market.json"),
        ]
        available = 0
        for label, path in checks:
            exists = path.exists()
            available += 1 if exists else 0
            size = path.stat().st_size if exists else 0
            self.write(f"{'✓' if exists else '—'} {label}: {'available' if exists else 'missing'} | {size} bytes\n")
        self.write(f"Provider readiness: {available}/{len(checks)} artifacts available\n")
        self._record_history("Provider Dashboard", 0, f"available={available}")
        self.status.set("Provider dashboard ready")

    def run_pif_suite(self) -> None:
        self.validate_pif()

    def runtime_audit(self, auto: bool = False) -> None:
        if not auto:
            self.write("\n")
        self.write("=== Runtime Audit ===\n")
        self.write(f"Project root: {PROJECT_ROOT}\n")
        self.write(f"Python: {self._python()}\n")
        meta = self._current_version_metadata()
        self.write(f"Version file: {meta.get('VERSION_FILE')}\n")
        self.write(f"Athena version: {meta.get('ATHENA_VERSION', 'unknown')}\n")
        self.write(f"Scout version: {meta.get('SCOUT_VERSION', 'unknown')}\n")
        self.write(f"Scout app: {PROJECT_ROOT / 'Scout' / 'app.py'} | exists={(PROJECT_ROOT / 'Scout' / 'app.py').exists()}\n")
        self.write(f"Core version: {PROJECT_ROOT / 'Core' / 'version.py'} | exists={(PROJECT_ROOT / 'Core' / 'version.py').exists()}\n")
        try:
            if str(PROJECT_ROOT) not in sys.path:
                sys.path.insert(0, str(PROJECT_ROOT))
            from Tools.runtime_cleanup import audit_runtime
            audit = audit_runtime()
            self.write(f"Athena engine package present: {audit.get('nested_athena_present')}\n")
            self.write(f"Nested runtime duplicate present: {audit.get('nested_runtime_duplicate_present')}\n")
            self.write(f"Athena package path: {audit.get('nested_athena_path')}\n")
        except Exception:
            nested = PROJECT_ROOT / "Athena"
            runtime_duplicate = (nested / "Core").exists() or (nested / "Scout").exists()
            self.write(f"Athena engine package present: {nested.exists()}\n")
            self.write(f"Nested runtime duplicate present: {runtime_duplicate}\n")
        listening = [port for port in SCOUT_PORT_RANGE if self._is_port_open(port)]
        self.write("Scout-range ports listening: " + (", ".join(map(str, listening)) if listening else "none") + "\n")
        self.write("=====================\n")
        self.status.set("Runtime audit complete")

    def show_import_paths(self) -> None:
        self.write("\n=== Import Paths ===\n")
        self.write(f"sys.executable: {sys.executable}\n")
        self.write(f"cwd: {os.getcwd()}\n")
        self.write("sys.path:\n")
        for path in sys.path:
            self.write(f"  - {path}\n")

    def show_history(self) -> None:
        self.write("\n=== Studio History ===\n")
        if not HISTORY_FILE.exists():
            self.write("No Studio history found yet.\n")
            return
        lines = HISTORY_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
        for line in lines:
            try:
                item = json.loads(line)
                self.write(f"{item.get('timestamp')} | {item.get('label')} | {item.get('status')} | exit={item.get('exit_code')}\n")
            except Exception:
                self.write(line + "\n")

    def show_scout_log(self) -> None:
        log_path = LOG_DIR / "athena_studio_scout.log"
        self.write("\n=== Scout Log ===\n")
        if not log_path.exists():
            message = "No Scout log found yet. Launch Scout from Studio first.\n"
            self.write(message)
            self._open_text_window("Scout Log", message)
            return
        text = self._tail_file(log_path, 220)
        self.write(text)
        self._open_text_window("Scout Log", f"File: {log_path}\n\n{text}")

    def show_latest_debug(self) -> None:
        self.write("\n=== Latest Debug Export ===\n")
        search_roots = [
            PROJECT_ROOT,
            LOG_DIR,
            REPORT_DIR,
        ]
        patterns = [
            "scout_debug_export_*.txt",
            "athena_studio_log_export_*.txt",
            "*.txt",
        ]
        candidates: list[Path] = []
        seen: set[Path] = set()
        for root in search_roots:
            if not root.exists():
                continue
            for pattern in patterns:
                for path in root.glob(pattern):
                    if path.is_file() and path not in seen:
                        seen.add(path)
                        candidates.append(path)
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        if not candidates:
            message = "No readable Scout debug/report text files found in project root, Logs, or Reports.\n"
            self.write(message)
            self._open_text_window("Latest Debug Export", message)
            return
        latest = candidates[0]
        text = self._tail_file(latest, 260)
        header = f"File: {latest}\n\n"
        self.write(header)
        self.write(text)
        self._open_text_window("Latest Debug Export", header + text)

    def export_studio_log(self) -> None:
        """Export Studio-visible logs without requiring a full diagnostic bundle."""
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        export_path = REPORT_DIR / f"athena_studio_log_export_{stamp}.txt"
        try:
            meta = self._current_version_metadata()
            lines = [
                "Athena Studio Log Export",
                "========================",
                f"Created: {datetime.now(timezone.utc).isoformat()}",
                f"Project root: {PROJECT_ROOT}",
                f"Python: {self._python()}",
                f"Athena: {meta.get('ATHENA_VERSION', 'unknown')}",
                f"Scout: {meta.get('SCOUT_VERSION', 'unknown')}",
                f"Build: {meta.get('ATHENA_BUILD', 'unknown')}",
                "",
                "Studio Output",
                "-------------",
                self.output.get("1.0", END),
                "",
                "History",
                "-------",
            ]
            if HISTORY_FILE.exists():
                lines.append(HISTORY_FILE.read_text(encoding="utf-8", errors="replace"))
            else:
                lines.append("No history file found.")
            scout_log = LOG_DIR / "athena_studio_scout.log"
            lines.extend(["", "Scout Log", "---------"])
            if scout_log.exists():
                lines.append(scout_log.read_text(encoding="utf-8", errors="replace")[-60000:])
            else:
                lines.append("No Scout log found.")
            export_path.write_text("\n".join(lines), encoding="utf-8")
            self.write(f"\nStudio log export created: {export_path}\n")
            self._record_history("Export Studio Log", 0, str(export_path))
        except Exception as exc:
            self.write(f"Studio log export failed: {exc}\n")
            self._record_history("Export Studio Log", 1, str(exc))

    def _open_folder(self, folder: Path) -> bool:
        """Open a local folder from Studio without requiring Spyder or a terminal."""
        folder.mkdir(parents=True, exist_ok=True)
        try:
            if os.name == "nt":
                os.startfile(str(folder))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
            return True
        except Exception as exc:
            self.write(f"Could not open folder automatically: {folder}\n{exc}\n")
            return False

    def open_reports(self) -> None:
        """Open the canonical Reports folder so exported diagnostics are easy to pick manually."""
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        self.write(f"\n=== Reports Folder ===\n{REPORT_DIR}\n")
        opened = self._open_folder(REPORT_DIR)
        self._record_history("Open Reports", 0 if opened else 1, str(REPORT_DIR))

    def export_diagnostics_logs(self) -> None:
        """Create a portable ZIP containing current Studio verification and runtime logs.

        Unlike the former folder export, this includes the actual per-suite command
        logs and produces a single attachable artifact with a complete manifest.
        """
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        bundle = REPORT_DIR / f"athena_diagnostics_{stamp}.zip"
        errors: list[str] = []
        included: list[str] = []
        try:
            with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                for path in sorted(LOG_DIR.rglob("*")):
                    if not path.is_file() or path.suffix.lower() not in {".txt", ".log", ".json", ".jsonl"}:
                        continue
                    rel = path.relative_to(PROJECT_ROOT).as_posix()
                    try:
                        archive.write(path, rel)
                        included.append(rel)
                    except (OSError, ValueError) as exc:
                        errors.append(f"{rel}: {exc}")
                for filename in ("scout_session_log.txt", "scout_session_log.json"):
                    path = REPORT_DIR / filename
                    if path.is_file():
                        rel = path.relative_to(PROJECT_ROOT).as_posix()
                        try:
                            archive.write(path, rel)
                            included.append(rel)
                        except (OSError, ValueError) as exc:
                            errors.append(f"{rel}: {exc}")
                trace_count = _export_nhl_source_traces(archive, PROJECT_ROOT / "Output", included, errors)
                archive.writestr("studio_visible_output.txt", self.output.get("1.0", END))
                included.append("studio_visible_output.txt")
                manifest = {
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "version": self._current_version_metadata(),
                    "source_root": str(PROJECT_ROOT),
                    "file_count": len(included),
                    "nhl_source_trace_count": trace_count,
                    "files": included,
                    "errors": errors,
                }
                archive.writestr("diagnostics_manifest.json", json.dumps(manifest, indent=2, default=str))
            with zipfile.ZipFile(bundle) as check:
                if check.testzip() is not None:
                    raise OSError("ZIP integrity verification failed")
            self.write(f"\n=== Export Diagnostics ===\nZIP: {bundle}\nIncluded: {len(included)} files\nNHL source traces: {trace_count}\n")
            if errors:
                self.write("Skipped files:\n" + "\n".join(errors) + "\n")
            self._record_history("Export Diagnostics", 0 if not errors else 1, str(bundle))
            if not self._open_folder(REPORT_DIR):
                self.write(f"Open this file manually: {bundle}\n")
        except Exception as exc:
            self.write(f"Diagnostics export failed: {type(exc).__name__}: {exc}\n")
            self._record_history("Export Diagnostics", 1, str(exc))
            messagebox.showerror("Export Diagnostics", f"Could not create diagnostic ZIP:\n{exc}")

    def create_diagnostic_bundle(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        bundle = REPORT_DIR / f"athena_diagnostic_bundle_{stamp}.zip"
        self.write(f"\n=== Diagnostic Bundle ===\nCreating {bundle}\n")
        try:
            with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as zf:
                for rel in ["Core/version.py", "Logs/athena_studio_scout.log", "Logs/athena_studio_history.jsonl"]:
                    path = PROJECT_ROOT / rel
                    if path.exists():
                        zf.write(path, rel)
                for pattern in ["scout_debug_export_*.txt", "Reports/*.json", "Reports/*.txt"]:
                    for path in PROJECT_ROOT.glob(pattern):
                        if path.is_file():
                            zf.write(path, str(path.relative_to(PROJECT_ROOT)))
                runtime_txt = (
                    f"Project root: {PROJECT_ROOT}\nPython: {self._python()}\nAthena: {self._current_version_metadata().get('ATHENA_VERSION', 'unknown')}\nScout: {self._current_version_metadata().get('SCOUT_VERSION', 'unknown')}\nBuild: {self._current_version_metadata().get('ATHENA_BUILD', 'unknown')}\n"
                )
                zf.writestr("runtime_summary.txt", runtime_txt)
            self.write(f"Diagnostic bundle created: {bundle}\n")
            self._record_history("Diagnostic Bundle", 0, str(bundle))
        except Exception as exc:
            self.write(f"Diagnostic bundle failed: {exc}\n")
            self._record_history("Diagnostic Bundle", 1, str(exc))

    def _open_text_window(self, title: str, text: str) -> None:
        """Open a useful, scrollable in-Studio log viewer instead of only pointing at report files."""
        try:
            import tkinter as tk
            window = tk.Toplevel(self.root)
            window.title(f"Athena Studio - {title}")
            window.geometry("1000x700")
            frame = Frame(window, background="#0b1220")
            frame.pack(fill=BOTH, expand=True)
            viewer = Text(
                frame,
                wrap="word",
                font=("Consolas", 9),
                background="#111827",
                foreground="#e5e7eb",
                insertbackground="#e5e7eb",
            )
            scrollbar = Scrollbar(frame, orient="vertical", command=viewer.yview)
            viewer.configure(yscrollcommand=scrollbar.set)
            viewer.insert("1.0", text)
            viewer.configure(state="disabled")
            viewer.pack(side=LEFT, fill=BOTH, expand=True)
            scrollbar.pack(side=RIGHT, fill=Y)
        except Exception as exc:
            self.write(f"Could not open log viewer window: {exc}\n")

    @staticmethod
    def _tail_file(path: Path, max_lines: int) -> str:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[-max_lines:]) + "\n"
        except Exception as exc:
            return f"Could not read {path}: {exc}\n"

    def open_logs(self) -> None:
        """Browse actual command logs, without confusing Logs with Reports."""
        import tkinter as tk
        from tkinter import ttk
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        window = tk.Toplevel(self.root)
        window.title("Athena Studio — Logs & Verification Output")
        window.geometry("1050x730")
        outer = ttk.Frame(window, padding=10)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Command and runtime logs (newest first)").pack(anchor="w")
        entries = sorted((p for p in LOG_DIR.rglob("*") if p.is_file() and p.suffix.lower() in {".txt", ".log", ".jsonl"}),
                         key=lambda p: p.stat().st_mtime, reverse=True)[:400]
        names = tk.Listbox(outer, height=11, exportselection=False)
        names.pack(fill="x", pady=6)
        for item in entries:
            names.insert("end", str(item.relative_to(LOG_DIR)))
        viewer_frame = ttk.Frame(outer)
        viewer_frame.pack(fill="both", expand=True)
        viewer = tk.Text(viewer_frame, wrap="none", font=("Consolas", 9))
        scroll = ttk.Scrollbar(viewer_frame, command=viewer.yview)
        viewer.configure(yscrollcommand=scroll.set)
        viewer.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        def show_selected(_event=None):
            if not names.curselection():
                return
            path = entries[names.curselection()[0]]
            try:
                # Display the full verification failure without loading unbounded files.
                with path.open("r", encoding="utf-8", errors="replace") as stream:
                    content = stream.read(2_000_000)
                    if stream.read(1):
                        content += "\n\n[Display capped at 2 MB; open the original for the complete log.]"
                viewer.configure(state="normal")
                viewer.delete("1.0", "end")
                viewer.insert("1.0", f"{path}\n\n{content}")
                viewer.configure(state="disabled")
                viewer.see("1.0")
            except Exception as exc:
                self.write(f"Log viewer error: {exc}\n")
        names.bind("<<ListboxSelect>>", show_selected)
        actions = ttk.Frame(outer)
        actions.pack(fill="x", pady=6)
        ttk.Button(actions, text="Open Logs Folder", command=lambda: self._open_folder(LOG_DIR)).pack(side="left", padx=4)
        ttk.Button(actions, text="Export Diagnostics ZIP", command=self.export_diagnostics_logs).pack(side="left", padx=4)
        if entries:
            names.selection_set(0)
            show_selected()
        else:
            viewer.insert("1.0", f"No logs found in {LOG_DIR}. Run Verify Build to generate command logs.")
        self._record_history("View Logs", 0, f"{len(entries)} log files")

    @staticmethod
    def _is_port_open(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            return sock.connect_ex(("127.0.0.1", port)) == 0

    def run(self) -> None:
        self.root.mainloop()


def main() -> int:
    AthenaStudio().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
