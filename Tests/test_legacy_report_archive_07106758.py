"""Legacy export preservation and explicit, lossless retirement acceptance."""
import json
import os
import subprocess
import tempfile
import time
import unittest
import zipfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from Tools import legacy_report_archive as legacy
from Tools import report_lifecycle as life


class LegacyArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'AthenaEngine'; self.root.mkdir()
        self.reports = self.root / 'Reports'; self.reports.mkdir()
        self.dest = Path(self.temp.name) / 'restore'; self.dest.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        (self.root / '.gitignore').write_text('Reports/\nRaw/\nOutput/\n')
        self.turn = {'journal_id': 'session:1', 'question': 'Current question', 'answer': {'text': 'Current response'}, 'user_visible_text': 'Current response'}
        self.journal = self.reports / 'scout_session_turns.jsonl'
        self.journal.write_text(json.dumps({'kind': 'turn', 'id': 'session:1', 'turn': self.turn}) + '\n', encoding='utf-8')
        self.original_journal = self.journal.read_bytes()
        self.retention = {k: 1 for k in life.CATEGORIES}

    def pair(self, i, *, variant=True, annotation='', raw=None, turns=None):
        stamp = f'20261021T123456{i:06d}Z'
        base = self.reports / ('scout_session_log_' + stamp)
        jp, tp = base.with_suffix('.json'), base.with_suffix('.txt')
        if turns is None:
            turns = [{**self.turn, 'answer': {'text': 'Historical response with unique details. ' * 2000}}] if variant else [self.turn]
        payload = {'created': '2026-10-21T12:34:56Z', 'version': 'v0.7.10.67.20', 'turn_count': len(turns), 'turns': turns}
        jp.write_bytes(raw if raw is not None else json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8'))
        tp.write_bytes((life.render_session_text(payload) + annotation).replace('\n', '\r\n').encode('utf-8'))
        return jp, tp

    def plan(self, archive=False):
        return life.preview(self.root, selected=('scout_exports',), retention=self.retention, archive_legacy=archive)

    def apply(self, plan):
        return life.apply(self.root, plan, approved=True)

    def test_preview_reasons_and_no_mutation(self):
        a = self.pair(1); b = self.pair(2, variant=False, annotation='Historical annotation'); c = self.pair(3, turns=[{**self.turn, 'journal_id': 'missing:1'}]); latest = self.pair(4)
        before = {p.name: p.read_bytes() for p in self.reports.iterdir()}
        report = self.plan()
        self.assertEqual(report['candidates'], [])
        self.assertEqual({x['reason'] for x in report['scout_generations']}, {'historical_record_variant', 'historical_text_variant', 'turn_not_in_journal', 'recent'})
        self.assertEqual(report['retained_summary']['canonical_journal']['bytes'], len(self.original_journal))
        plan = self.plan(True)
        self.assertEqual(len(plan['candidates']), 6)
        self.assertEqual(plan['archive_source_bytes'], sum(p.stat().st_size for p in a+b+c))
        self.assertEqual(plan['direct_remove_bytes'], 0)
        self.assertEqual({p.name: p.read_bytes() for p in self.reports.iterdir()}, before)
        self.assertTrue(all(p.exists() for p in latest))

    def test_exact_round_trip_and_dedup(self):
        turns = [{**self.turn, 'journal_id': 'historical:'+str(i), 'question': f'Question {i}', 'answer': {'text': ('Line with unique details '+str(i)+' — Toronto\n')*600}} for i in range(40)]
        a = self.pair(1, turns=turns, annotation='\nHand-written notes α')
        b = self.pair(2, turns=turns+[self.turn], annotation='\nAdditional historical note β')
        newest = self.pair(3)
        originals = {p.name: p.read_bytes() for p in a+b}
        plan = self.plan(True)
        with self.assertRaises(ValueError): life.apply(self.root, plan)
        result = self.apply(plan)
        self.assertEqual(result['status'], 'complete'); self.assertEqual(len(result['removed']),4)
        self.assertTrue(all(not p.exists() for p in a+b)); self.assertTrue(all(p.exists() for p in newest))
        info = result['verified_archive']; self.assertTrue(info['verified']); self.assertEqual(info['original_files'],4)
        self.assertLess(info['bytes'], sum(map(len, originals.values()))//5)
        manifest, _ = legacy.verify_archive(self.root, info['path'])
        self.assertLess(info['unique_chunks'], sum(len(x['chunks']) for x in manifest['files']))
        self.assertGreater(result['net_measured_logical_bytes'], 0)
        self.assertEqual(self.journal.read_bytes(), self.original_journal)
        for stamp in [life.classify('Reports/'+a[0].name)[2], life.classify('Reports/'+b[0].name)[2]]:
            restored = legacy.restore_pair(self.root, info['path'], stamp, self.dest)
            self.assertEqual(restored['status'], 'restored')
        self.assertEqual({p.name:p.read_bytes() for p in self.dest.iterdir()}, originals)
        self.assertEqual(len(legacy.archive_catalog(self.root,info['path'])),4)
        self.assertEqual(self.plan(True)['retained_summary']['legacy_archive']['bytes'],info['bytes'])
        self.assertEqual(self.plan(True)['candidates'], [])

    def test_missing_journal_and_invalid_legacy_format_archive_exact_bytes(self):
        a = self.pair(1, raw=b'non-JSON old format\x00\xff'*8000)
        self.pair(2); self.journal.unlink()
        before = {p.name:p.read_bytes() for p in a}
        self.assertFalse(self.plan()['candidates'])
        result = self.apply(self.plan(True)); info = result['verified_archive']
        self.assertEqual(len(result['removed']),2); self.assertFalse(self.journal.exists())
        legacy.restore_pair(self.root,info['path'],life.classify('Reports/'+a[0].name)[2],self.dest)
        self.assertEqual({p.name:p.read_bytes() for p in self.dest.iterdir()}, before)

    def test_direct_and_archive_actions_coexist(self):
        direct = self.pair(1,variant=False); archive = self.pair(2); self.pair(3)
        plan = self.plan(True)
        self.assertEqual(plan['direct_remove_bytes'],sum(p.stat().st_size for p in direct))
        self.assertEqual(plan['archive_source_bytes'],sum(p.stat().st_size for p in archive))
        result=self.apply(plan); self.assertEqual(len(result['removed']),4)
        self.assertEqual({x['action'] for x in result['removed']},{'remove','archive'})
        self.assertEqual(result['verified_archive']['original_files'],2)

    def test_pin_git_incomplete_and_recent_protected(self):
        pinned=self.pair(1); Path(str(pinned[0])+'.pin').touch()
        tracked=self.pair(2); subprocess.run(['git','-C',str(self.root),'add','-f',str(tracked[0])],check=True)
        incomplete=self.pair(3); incomplete[1].unlink(); latest=self.pair(4)
        plan=self.plan(True)
        self.assertFalse(plan['candidates']); self.assertEqual({x['reason'] for x in plan['scout_generations']},{'pinned','git_protected','incomplete_pair','recent'})
        self.assertTrue(all(p.exists() for p in pinned+tracked+latest))

    def test_changed_after_preview_or_partial_approval_blocks_group(self):
        pair=self.pair(1); self.pair(2); plan=self.plan(True)
        partial={**plan,'candidates':plan['candidates'][:1]}
        self.assertFalse(self.apply(partial)['removed']); self.assertTrue(all(p.exists() for p in pair))
        pair[0].write_bytes(pair[0].read_bytes()+b'changed'); self.assertFalse(self.apply(plan)['removed'])
        self.assertTrue(all(p.exists() for p in pair))

    def test_failed_archive_never_retires_originals(self):
        pair=self.pair(1); self.pair(2); plan=self.plan(True)
        with patch.object(legacy,'create_archive',side_effect=OSError('disk full')):
            result=self.apply(plan)
        self.assertEqual(result['status'],'completed_with_skips'); self.assertEqual(result['archive_error'],'OSError')
        self.assertEqual(len(result['skipped']),2); self.assertTrue(all(p.exists() for p in pair)); self.assertFalse(result['removed'])

    def test_partial_archive_write_failure_cleans_own_staging(self):
        pair=self.pair(1); self.pair(2); plan=self.plan(True)
        def broken_chunks(handle):
            yield b'partial data'
            raise OSError('synthetic disk failure mid-write')
        with patch.object(legacy,'_chunks',side_effect=broken_chunks): result=self.apply(plan)
        self.assertEqual(result['archive_error'],'OSError'); self.assertFalse(result['removed'])
        self.assertTrue(all(p.exists() for p in pair)); self.assertFalse(list(self.reports.glob('*.partial')))
        self.assertFalse(list(self.reports.glob('scout_legacy_archive_*.zip')))

    def test_corrupted_archive_after_verification_blocks_retirement(self):
        pair=self.pair(1); self.pair(2); plan=self.plan(True); real=legacy.create_archive
        def corrupted(*args,**kwargs):
            result=real(*args,**kwargs); path=self.root/result['path']; path.write_bytes(b'corrupt')
            return result
        with patch.object(legacy,'create_archive',side_effect=corrupted): result=self.apply(plan)
        self.assertEqual(len(result['skipped']),2); self.assertFalse(result['removed']); self.assertTrue(all(p.exists() for p in pair))
        with self.assertRaises(zipfile.BadZipFile): legacy.verify_archive(self.root,result['verified_archive']['path'])

    def test_changed_source_after_archival_blocks_pair(self):
        pair=self.pair(1); self.pair(2); plan=self.plan(True); real=legacy.create_archive
        def changed(*args,**kwargs):
            result=real(*args,**kwargs); pair[1].write_bytes(pair[1].read_bytes()+b'new annotation'); return result
        with patch.object(legacy,'create_archive',side_effect=changed): result=self.apply(plan)
        self.assertFalse(result['removed']); self.assertTrue(all(p.exists() for p in pair)); self.assertTrue(result['verified_archive']['verified'])

    def test_tiny_archive_that_cannot_save_space_is_refused(self):
        pair=self.pair(1); pair[0].write_bytes(b'{}'); pair[1].write_bytes(b'x'); self.pair(2)
        result=self.apply(self.plan(True)); self.assertEqual(result['archive_error'],'ValueError'); self.assertFalse(result['removed'])
        self.assertTrue(all(p.exists() for p in pair)); self.assertEqual(list(self.reports.glob('scout_legacy_archive_*.zip')),[])

    def test_restore_refuses_overwrite_and_live_workspace(self):
        pair=self.pair(1); self.pair(2); info=self.apply(self.plan(True))['verified_archive']
        stamp=life.classify('Reports/'+pair[0].name)[2]
        target=self.dest/pair[0].name; target.write_bytes(b'keep')
        with self.assertRaises(FileExistsError): legacy.restore_pair(self.root,info['path'],stamp,self.dest)
        with self.assertRaises(ValueError): legacy.restore_pair(self.root,info['path'],stamp,self.reports)
        self.assertEqual(target.read_bytes(),b'keep'); self.assertEqual(self.journal.read_bytes(),self.original_journal)

    def test_archive_tampered_manifest_and_path_traversal_rejected(self):
        self.pair(1); self.pair(2); info=self.apply(self.plan(True))['verified_archive']; p=self.root/info['path']
        with zipfile.ZipFile(p) as zf: members={n:zf.read(n) for n in zf.namelist()}
        manifest=json.loads(members['manifest.json']); manifest['files'][0]['path']='Reports/../outside.json'; members['manifest.json']=json.dumps(manifest).encode()
        with zipfile.ZipFile(p,'w') as zf:
            for n,v in members.items(): zf.writestr(n,v)
        with self.assertRaises(ValueError): legacy.verify_archive(self.root,info['path'])
        self.assertFalse((self.root/'outside.json').exists())

    def test_gui_opt_in_preview_apply_and_restore(self):
        import tkinter as tk
        import Tools.athena_studio as studio_mod
        a=self.pair(1); self.pair(2); originals={p.name:p.read_bytes() for p in a}
        life.save_policy(self.root,self.retention,False,False)
        with ExitStack() as stack:
            stack.enter_context(patch.object(studio_mod,'PROJECT_ROOT',self.root))
            for n in ('refresh_status','_startup_cleanup_observation','_save_studio_settings'): stack.enter_context(patch.object(studio_mod.AthenaStudio,n))
            stack.enter_context(patch.object(studio_mod.AthenaStudio,'_load_studio_settings',return_value={}))
            stack.enter_context(patch.object(studio_mod.messagebox,'askyesno',return_value=True))
            try: studio=studio_mod.AthenaStudio()
            except tk.TclError as exc:
                if 'display' in str(exc).lower(): self.skipTest('display required')
                raise
            def widgets(parent):
                for w in parent.winfo_children(): yield w; yield from widgets(w)
            def wait(pred):
                deadline=time.monotonic()+25
                while not pred() and time.monotonic()<deadline: studio.root.update(); time.sleep(.02)
                self.assertTrue(pred())
            try:
                studio.show_storage_cleanup(); studio.root.update(); win=studio._storage_cleanup_window
                buttons={w.cget('text'):w for w in widgets(win) if isinstance(w,tk.ttk.Button)}
                check=next(w for w in widgets(win) if isinstance(w,tk.ttk.Checkbutton) and 'Consolidate unverified' in w.cget('text'))
                check.invoke(); buttons['Preview Cleanup'].invoke(); wait(lambda:str(buttons['Apply Approved Cleanup'].cget('state'))=='normal')
                buttons['Copy Report'].invoke(); preview=studio.root.clipboard_get(); self.assertIn('historical_record_variant',preview); self.assertIn('ARCHIVE',preview)
                buttons['Apply Approved Cleanup'].invoke(); wait(lambda:str(buttons['Preview Cleanup'].cget('state'))=='normal')
                buttons['Copy Report'].invoke(); receipt=json.loads(studio.root.clipboard_get()); self.assertEqual(len(receipt['removed']),2)
                with patch.object(studio_mod.filedialog,'askopenfilename',return_value=str(self.root/receipt['verified_archive']['path'])),patch.object(studio_mod.filedialog,'askdirectory',return_value=str(self.dest)):
                    buttons['Restore Archived Generation…'].invoke(); wait(lambda:any(isinstance(w,tk.ttk.Button) and w.cget('text')=='Choose folder and restore' for w in widgets(win)))
                    next(w for w in widgets(win) if isinstance(w,tk.ttk.Button) and w.cget('text')=='Choose folder and restore').invoke()
                    wait(lambda:all((self.dest/name).exists() for name in originals) and str(buttons['Preview Cleanup'].cget('state'))=='normal')
                self.assertEqual({p.name:p.read_bytes() for p in self.dest.iterdir()},originals)
                buttons['Close'].invoke()
            finally: studio.root.destroy()


if __name__=='__main__': unittest.main()
