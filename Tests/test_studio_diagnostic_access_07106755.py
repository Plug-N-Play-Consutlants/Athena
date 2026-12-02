"""Real Tk smoke test; requires a graphical session (Xvfb on headless Linux)."""
import unittest
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import ExitStack
from zipfile import ZipFile
import Tools.athena_studio as module
from unittest.mock import patch
from Tools.athena_studio import AthenaStudio, FANTRAX_RULES_HISTORY_LABEL
import tkinter as tk

class StudioDiagnosticAccessTests(unittest.TestCase):
    def test_access_independent_of_developer_mode_and_geometry(self):
        with patch.object(AthenaStudio, '_load_studio_settings', return_value={}), \
             patch.object(AthenaStudio, 'refresh_status'), \
             patch.object(AthenaStudio, '_startup_cleanup_observation'), \
             patch.object(AthenaStudio, '_save_studio_settings'), \
             patch.object(AthenaStudio, 'open_logs') as open_logs, \
             patch.object(AthenaStudio, 'open_reports') as open_reports, \
             patch.object(AthenaStudio, '_show_fantrax_period_diagnostic') as discovery:
            try:
                studio = AthenaStudio()
            except tk.TclError as exc:
                if 'display' in str(exc).lower():
                    self.skipTest('Graphical display required')
                raise
            try:
                def labels(menu):
                    return [menu.entrycget(i, 'label') for i in range(menu.index('end')+1)]
                diagnostics, logs, reports = studio.access_submenus
                for enabled in (False, True, False):
                    studio.developer_mode.set(enabled)
                    studio._toggle_developer_mode()
                    for size in ('1280x860', '800x600'):
                        studio.root.geometry(size)
                        studio.root.update()
                        self.assertTrue(studio.root.cget('menu'))
                        self.assertIn('Diagnostics', labels(studio.access_menu))
                        self.assertIn(FANTRAX_RULES_HISTORY_LABEL, labels(diagnostics))
                        self.assertTrue(studio.output.winfo_ismapped())
                        logs.invoke(labels(logs).index('View Logs'))
                        reports.invoke(labels(reports).index('Open Reports'))
                        diagnostics.invoke(labels(diagnostics).index(FANTRAX_RULES_HISTORY_LABEL))
                self.assertEqual(open_logs.call_count, 6)
                self.assertEqual(open_reports.call_count, 6)
                self.assertEqual(discovery.call_count, 6)
                discovery.assert_called_with(rules_history=True)
            finally:
                studio.root.destroy()

    def test_real_log_export_and_report_copy(self):
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            logs = root / 'Logs'; reports = root / 'Reports'
            logs.mkdir(); reports.mkdir()
            (logs / 'sample.txt').write_text('studio diagnostic fixture', encoding='utf-8')
            for name, value in {'PROJECT_ROOT': root, 'LOG_DIR': logs, 'REPORT_DIR': reports,
                                'HISTORY_FILE': logs / 'history.jsonl'}.items():
                stack.enter_context(patch.object(module, name, value))
            for name in ('refresh_status', '_startup_cleanup_observation', '_save_studio_settings'):
                stack.enter_context(patch.object(AthenaStudio, name))
            stack.enter_context(patch.object(AthenaStudio, '_load_studio_settings', return_value={}))
            stack.enter_context(patch.object(AthenaStudio, '_open_folder', return_value=True))
            try:
                studio = AthenaStudio()
            except tk.TclError as exc:
                if 'display' in str(exc).lower():
                    self.skipTest('Graphical display required')
                raise
            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)
            try:
                studio.open_logs()
                studio.root.update()
                viewer = next(w for w in widgets(studio.root) if isinstance(w, tk.Text) and w is not studio.output)
                self.assertIn('studio diagnostic fixture', viewer.get('1.0', 'end'))
                studio.export_diagnostics_logs()
                with ZipFile(next(reports.glob('athena_diagnostics_*.zip'))) as z:
                    self.assertEqual(z.read('Logs/sample.txt'), b'studio diagnostic fixture')
                    self.assertIsNone(z.testzip())
                studio._show_fantrax_period_diagnostic(rules_history=True)
                studio.root.update()
                dialog = next(w for w in studio.root.winfo_children() if isinstance(w, tk.Toplevel) and w.title()==FANTRAX_RULES_HISTORY_LABEL)
                entries = [w for w in widgets(dialog) if isinstance(w, tk.ttk.Entry)]
                for entry, value in zip(entries, ('2026','8','2026-11-22')):
                    entry.delete(0,'end'); entry.insert(0,value)
                path = root / 'Output' / 'fantrax_rules_history_2026_p08_2026-11-22.json'
                path.parent.mkdir(); payload = {'schema':'athena.fantrax_rules_history_discovery.v1','ledger_written':False}
                path.write_text(json.dumps(payload),encoding='utf-8')
                for label in ('View Report','Copy Report'):
                    button = next(w for w in widgets(dialog) if isinstance(w, tk.ttk.Button) and w.cget('text')==label)
                    button.invoke()
                self.assertEqual(json.loads(studio.root.clipboard_get()),payload)
            finally:
                studio.root.destroy()

if __name__ == '__main__':
    unittest.main()
