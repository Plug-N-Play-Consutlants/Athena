"""Local inspection: isolated fixtures and actual Studio callback flow."""
import json
import os
import shutil
import subprocess
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from contextlib import ExitStack

from Tools.storage_audit import scan_storage, SCHEMA, _linked


class StorageAuditTests(unittest.TestCase):
    def test_inventory_duplicates_and_no_mutation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, data in [('Raw/a.json', b'a'*100), ('Output/a.json', b'a'*100),
                               ('Output/b.json', b'b'*100), ('Configuration/secrets.local.json', b'a'*100),
                               ('Logs/trace.log', b'xyz'), ('empty.txt', b'')]:
                p = root/name; p.parent.mkdir(exist_ok=True); p.write_bytes(data)
            before = {p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
                      for p in root.rglob('*') if p.is_file()}
            r = scan_storage(root)
            self.assertEqual(r['schema'], SCHEMA)
            self.assertEqual(r['totals']['logical_bytes'], 403)
            self.assertEqual(r['totals']['files'], 6)
            self.assertEqual(r['totals']['folders_excluding_root'], 4)
            self.assertEqual(r['duplicates']['groups_found'], 1)
            self.assertEqual(r['duplicates']['additional_logical_bytes_not_approved_reclaim'],100)
            self.assertEqual(r['duplicates']['hashed_files'], 3)
            self.assertEqual(r['duplicates']['largest_groups'][0]['paths'], ['Output/a.json', 'Raw/a.json'])
            self.assertNotIn('secrets.local.json', json.dumps(r))
            self.assertEqual(sum(x['bytes'] for x in r['top_level']),403)
            self.assertEqual(sum(x['bytes'] for x in r['storage_categories']),403)
            self.assertEqual(sum(x['bytes'] for x in r['modified_dates_utc']),403)
            self.assertTrue(r['read_only']); self.assertFalse(r['cleanup_applied'])
            self.assertEqual(before, {p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
                                      for p in root.rglob('*') if p.is_file()})

    def test_hardlink_and_symlink_exclusion(self):
        with TemporaryDirectory() as tmp, TemporaryDirectory() as outside:
            root = Path(tmp); (root/'a').write_bytes(b'hello'); (root/'b').write_bytes(b'hello')
            try: os.link(root/'a', root/'hard')
            except OSError: self.skipTest('hardlinks unavailable')
            (Path(outside)/'external').write_bytes(b'x'*1000)
            try: (root/'link').symlink_to(outside, target_is_directory=True)
            except OSError: pass
            r = scan_storage(root)
            self.assertEqual(r['totals']['logical_bytes'],15)
            self.assertEqual(r['totals']['additional_hardlink_paths'],1)
            self.assertEqual(r['duplicates']['additional_logical_bytes_not_approved_reclaim'],5)
            self.assertNotIn('external', json.dumps(r))
            if (root/'link').is_symlink(): self.assertEqual(r['skipped_links_or_reparse_points'],1)

    def test_windows_reparse_attribute(self):
        from types import SimpleNamespace
        import stat
        self.assertTrue(_linked(SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)))

    def test_cancel_and_metadata_only(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp); (root/'a').write_bytes(b'x'); (root/'b').write_bytes(b'x')
            cancel = threading.Event(); cancel.set()
            self.assertEqual(scan_storage(root,cancel=cancel)['status'],'cancelled_partial')
            r=scan_storage(root,hash_duplicates=False)
            self.assertFalse(r['duplicates']['enabled']); self.assertEqual(r['duplicates']['hashed_files'],0)
            self.assertEqual(r['totals']['files'],2)

    @unittest.skipUnless(shutil.which('git'), 'Git not installed')
    def test_git_index_and_ignore(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            subprocess.run(['git','init','-q',str(root)],check=True)
            (root/'.gitignore').write_text('Raw/\n')
            (root/'a.txt').write_bytes(b'abc'); (root/'b.txt').write_bytes(b'xy')
            (root/'Raw').mkdir(); (root/'Raw'/'x').write_bytes(b'12345')
            subprocess.run(['git','-C',str(root),'add','a.txt'],check=True)
            index=(root/'.git'/'index').read_bytes()
            r=scan_storage(root)
            self.assertEqual(r['git_status'],'available')
            rows={x['name']:x for x in r['git_classification']}
            self.assertEqual(rows['tracked']['bytes'],3)
            self.assertEqual(rows['ignored']['bytes'],5)
            self.assertEqual(rows['untracked']['files'],2)
            self.assertEqual((root/'.git'/'index').read_bytes(),index)

    def test_cancel_during_hash(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp); (root/'a').write_bytes(b'x'); (root/'b').write_bytes(b'x')
            c=threading.Event()
            r=scan_storage(root,cancel=c,progress=lambda msg:c.set() if msg.startswith('Checking') else None)
            self.assertEqual(r['status'],'cancelled_partial'); self.assertEqual(r['duplicates']['hashed_files'],0)
            self.assertEqual(r['totals']['files'],2)

    def test_changed_file_is_not_claimed_duplicate(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp); (root/'a').write_bytes(b'x'); (root/'b').write_bytes(b'x')
            def progress(msg):
                if msg.startswith('Checking'): (root/'b').write_bytes(b'changed')
            r=scan_storage(root,progress=progress)
            self.assertEqual(r['status'],'completed_with_skips')
            self.assertEqual(r['errors']['file_changed'],1)
            self.assertEqual(r['duplicates']['groups_found'],0)

    def test_gui_real_menu_run_copy(self):
        import tkinter as tk
        import Tools.athena_studio as mod
        from Tools.athena_studio import AthenaStudio, STORAGE_AUDIT_LABEL
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            root=Path(tmp); (root/'fixture.txt').write_text('fixture')
            stack.enter_context(patch.object(mod,'PROJECT_ROOT',root))
            for name in ('refresh_status','_startup_cleanup_observation','_save_studio_settings'):
                stack.enter_context(patch.object(AthenaStudio,name))
            stack.enter_context(patch.object(AthenaStudio,'_load_studio_settings',return_value={}))
            try: studio=AthenaStudio()
            except tk.TclError as exc:
                if 'display' in str(exc).lower(): self.skipTest('Graphical display required')
                raise
            def widgets(parent):
                for w in parent.winfo_children():
                    yield w; yield from widgets(w)
            try:
                menu=studio.access_submenus[0]
                labels=[menu.entrycget(i,'label') for i in range(menu.index('end')+1)]
                self.assertIn(STORAGE_AUDIT_LABEL, labels)
                menu.invoke(labels.index(STORAGE_AUDIT_LABEL)); studio.root.update()
                window=next(w for w in studio.root.winfo_children() if isinstance(w,tk.Toplevel) and w.title()==STORAGE_AUDIT_LABEL)
                buttons={w.cget('text'):w for w in widgets(window) if isinstance(w,tk.ttk.Button)}
                buttons['Run Audit'].invoke()
                deadline=time.monotonic()+10
                while str(buttons['Copy Report'].cget('state'))=='disabled' and time.monotonic()<deadline:
                    studio.root.update(); time.sleep(.025)
                self.assertEqual(str(buttons['Copy Report'].cget('state')),'normal')
                buttons['Copy Report'].invoke()
                r=json.loads(studio.root.clipboard_get())
                self.assertEqual(r['schema'],SCHEMA); self.assertEqual(r['totals']['files'],1)
                self.assertFalse(r['cleanup_applied'])
                buttons['Close'].invoke()
            finally: studio.root.destroy()

if __name__=='__main__': unittest.main()
