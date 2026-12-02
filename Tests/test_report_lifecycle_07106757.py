import json, os, subprocess, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import ExitStack
from Tools import report_lifecycle as life

class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.reports=self.root/'Reports'; self.reports.mkdir()
        subprocess.run(['git','init','-q',str(self.root)],check=True)
        (self.root/'.gitignore').write_text('Reports/\nRaw/\nOutput/\n')
        self.turn={'journal_id':'abc:1','question':'question','answer':{'text':'answer'},'user_visible_text':'answer'}
        self.journal=self.reports/'scout_session_turns.jsonl'
        self.journal.write_text(json.dumps({'kind':'turn','id':'abc:1','turn':self.turn})+'\n')
    def pair(self,i,turn=None):
        stamp=f'20261101T000000{i:06d}Z'; p=self.reports/f'scout_session_log_{stamp}'
        created='2026-11-01T00:00:00+00:00'
        jp=p.with_suffix('.json'); tp=p.with_suffix('.txt')
        payload={'created':created,'version':'v0.7.10.67.56','turn_count':1,'turns':[self.turn if turn is None else turn]}
        jp.write_text(json.dumps(payload)); tp.write_text(life.render_session_text(payload))
        return jp,tp
    def plan(self,selected=('scout_exports',)):
        return life.preview(self.root,selected=selected,retention={k:1 for k in life.CATEGORIES})
    def test_preview_and_apply(self):
        old=self.pair(1); newest=self.pair(2); raw=self.root/'Raw'; raw.mkdir(); evidence=raw/'data.json'; evidence.write_text('preserve')
        plan=self.plan(); self.assertEqual(len(plan['candidates']),2); self.assertTrue(all(x.exists() for x in old))
        with self.assertRaises(ValueError): life.apply(self.root,plan)
        result=life.apply(self.root,plan,approved=True)
        self.assertEqual(len(result['removed']),2); self.assertEqual(result['removed_logical_bytes'],plan['bytes']); self.assertTrue(all(not x.exists() for x in old))
        self.assertTrue(all(x.exists() for x in newest)); self.assertTrue(self.journal.exists()); self.assertEqual(evidence.read_text(),'preserve')
        self.assertEqual(result['before']['logical_bytes']-result['after']['logical_bytes'],plan['bytes'])
    def test_pin_track_incomplete_unverified(self):
        pinned=self.pair(1); Path(str(pinned[0])+'.pin').touch(); tracked=self.pair(2)
        subprocess.run(['git','-C',str(self.root),'add','-f',str(tracked[0])],check=True)
        incomplete=self.pair(3); incomplete[1].unlink(); self.pair(4,{**self.turn,'question':'different'})
        self.pair(5); self.assertEqual(self.plan()['candidates'],[])
    def test_changed_and_new_pin(self):
        old=self.pair(1); self.pair(2); plan=self.plan(); old[0].write_text('{}'); result=life.apply(self.root,plan,approved=True)
        self.assertEqual(result['removed'],[]); self.assertTrue(old[1].exists())
        old2=self.pair(0); plan=self.plan(); Path(str(old2[1])+'.pin').touch(); result=life.apply(self.root,plan,approved=True)
        self.assertTrue(all(x.exists() for x in old2)); self.assertEqual(result['removed'],[])
    def test_preview_receipts_and_unknown(self):
        d=self.reports/'repository_cleanup'; d.mkdir()
        for i,applied in enumerate([True,False,False]): (d/f'repository_safe_cleanup_20261101_00000{i}.json').write_text(json.dumps({'applied':applied}))
        unknown=d/'other_20261101_000000.json'; unknown.write_text('{}'); plan=self.plan(('preview_reports',)); self.assertEqual(len(plan['candidates']),1)
        self.assertTrue(plan['candidates'][0]['path'].endswith('000001.json')); result=life.apply(self.root,plan,approved=True); self.assertEqual(len(result['removed']),1); self.assertTrue(unknown.exists())
    def test_invalid_journal_blocks_scout(self):
        self.pair(1); self.pair(2); self.journal.write_text('bad'); self.assertEqual(self.plan()['candidates'],[])
    def test_automatic_only_managed_pairs(self):
        legacy=self.pair(1); a=self.pair(2); b=self.pair(3)
        life.save_policy(self.root,{k:1 for k in life.CATEGORIES},True)
        self.assertEqual(life.record_scout_export(self.root,a,'abc:1'),0)
        self.assertEqual(life.record_scout_export(self.root,b,'abc:1'),2)
        self.assertTrue(all(x.exists() for x in legacy+b)); self.assertTrue(all(not x.exists() for x in a)); self.assertTrue(self.journal.exists())
    def test_symlink_refusal(self):
        old=self.pair(1); self.pair(2)
        with tempfile.TemporaryDirectory() as td:
            target=Path(td)/'data'; target.write_text('outside'); old[0].unlink()
            try: old[0].symlink_to(target)
            except OSError: self.skipTest('symlink unavailable')
            self.assertEqual(self.plan()['candidates'],[]); self.assertEqual(target.read_text(),'outside')
    def test_no_git_fails_closed(self):
        import shutil
        self.pair(1); self.pair(2); shutil.rmtree(self.root/'.git'); self.assertEqual(self.plan()['status'],'blocked_git_unavailable')
    def test_annotated_text_preserved(self):
        old=self.pair(1); self.pair(2)
        with old[1].open('a') as f: f.write('Important annotation')
        self.assertEqual(self.plan()['candidates'],[])
    def test_routine_auto_retention(self):
        folder=self.reports/'repository_audit'; folder.mkdir()
        def write(i,status='pass'):
            p=folder/f'repository_audit_20261101_00000{i}.json'; p.write_text(json.dumps({'status':status})); return p
        legacy=write(0); a=write(1); failed=write(2,'fail'); b=write(3)
        life.save_policy(self.root,{k:1 for k in life.CATEGORIES},False,True)
        life.record_routine_reports(self.root,[a]); life.record_routine_reports(self.root,[failed]); self.assertEqual(life.record_routine_reports(self.root,[b]),1)
        self.assertFalse(a.exists()); self.assertTrue(all(x.exists() for x in [legacy,b,failed]))
        c=write(4); life.save_policy(self.root,{k:1 for k in life.CATEGORIES},False,False); life.record_routine_reports(self.root,[c]); self.assertTrue(b.exists())
    def test_validation_sample_protection(self):
        from Core.execution_trace import sample_execution_trace, persist_execution_trace
        folder=self.reports/'execution_trace_validation_tmp'
        old=persist_execution_trace(sample_execution_trace(),folder=folder); time.sleep(.01)
        newest=persist_execution_trace(sample_execution_trace(),folder=folder); time.sleep(.01)
        bad=persist_execution_trace(sample_execution_trace(),folder=folder)
        data=json.loads(bad.read_text()); data['prompt']='unique production evidence'; bad.write_text(json.dumps(data))
        plan=self.plan(('validation_samples',)); self.assertEqual(len(plan['candidates']),2)
        result=life.apply(self.root,plan,approved=True); self.assertEqual(len(result['removed']),2); self.assertTrue(bad.exists())
    def test_windows_handle_metadata_compatibility(self):
        from types import SimpleNamespace
        from Tools.storage_audit import _handle_matches
        path=SimpleNamespace(st_dev=9,st_ino=123,st_size=100,st_mtime_ns=42,st_ctime_ns=7)
        handle=SimpleNamespace(st_dev=0,st_ino=0,st_size=100,st_mtime_ns=42,st_ctime_ns=0)
        self.assertTrue(_handle_matches(handle,path,windows=True)); self.assertFalse(_handle_matches(handle,path,windows=False))
        handle.st_size=101; self.assertFalse(_handle_matches(handle,path,windows=True))
    def test_scout_scopes(self):
        import Scout.app as app
        with ExitStack() as stack:
            for name,value in [('PROJECT_ROOT',self.root),('SESSION_JOURNAL',self.journal),('SESSION_TRANSCRIPT',[]),('SESSION_INSTANCE','current')]: stack.enter_context(patch.object(app,name,value))
            life.save_policy(self.root,{k:10 for k in life.CATEGORIES},False)
            app._record_session_turn('new','public',{'title':'new'})
            r=app._write_session_log(); self.assertTrue(r['ok']); self.assertEqual(r['turn_count'],1)
            app._record_session_turn('next','public',{'title':'next'}); r=app._write_session_log('incremental'); self.assertEqual(r['turn_count'],1)
            self.assertFalse(app._write_session_log('incremental')['ok'])
            self.assertEqual(app._write_session_log('current')['turn_count'],2); self.assertEqual(app._write_session_log('full')['turn_count'],3)
            self.assertFalse(app._write_session_log('bad')['ok']); self.assertTrue(self.journal.exists())
    def test_canonical_runtime_never_quarantined(self):
        from Tools import runtime_cleanup
        pkg=self.root/'Athena'; (pkg/'Core').mkdir(parents=True); active=pkg/'request_execution.py'; active.write_text('source')
        with patch.object(runtime_cleanup,'PROJECT_ROOT',self.root),patch.object(runtime_cleanup,'ARCHIVE_DIR',self.root/'Archive/runtime_quarantine'):
            report=runtime_cleanup.clean_runtime(); self.assertFalse(report.nested_athena_quarantined); self.assertEqual(report.status,'WARN'); self.assertTrue(active.exists()); self.assertTrue((pkg/'Core').exists())
    def test_gui_preview_apply(self):
        import tkinter as tk
        import Tools.athena_studio as mod
        self.pair(1); self.pair(2); life.save_policy(self.root,{k:1 for k in life.CATEGORIES},False)
        with ExitStack() as stack:
            stack.enter_context(patch.object(mod,'PROJECT_ROOT',self.root))
            for n in ('refresh_status','_startup_cleanup_observation','_save_studio_settings'): stack.enter_context(patch.object(mod.AthenaStudio,n))
            stack.enter_context(patch.object(mod.AthenaStudio,'_load_studio_settings',return_value={}))
            stack.enter_context(patch.object(mod.messagebox,'askyesno',return_value=True))
            try: studio=mod.AthenaStudio()
            except tk.TclError as exc:
                if 'display' in str(exc).lower(): self.skipTest('display required')
                raise
            def widgets(parent):
                for w in parent.winfo_children(): yield w; yield from widgets(w)
            def wait(pred):
                deadline=time.monotonic()+15
                while not pred() and time.monotonic()<deadline: studio.root.update(); time.sleep(.02)
                self.assertTrue(pred())
            try:
                menu=studio.access_submenus[0]; labels=[menu.entrycget(i,'label') for i in range(menu.index('end')+1)]
                menu.invoke(labels.index(mod.STORAGE_CLEANUP_LABEL)); studio.root.update()
                win=studio._storage_cleanup_window; buttons={w.cget('text'):w for w in widgets(win) if isinstance(w,tk.ttk.Button)}
                buttons['Preview Cleanup'].invoke(); wait(lambda:str(buttons['Apply Approved Cleanup'].cget('state'))=='normal')
                buttons['Copy Report'].invoke(); self.assertIn('Candidates: 2',studio.root.clipboard_get()); buttons['Apply Approved Cleanup'].invoke()
                wait(lambda:str(buttons['Preview Cleanup'].cget('state'))=='normal'); buttons['Copy Report'].invoke(); result=json.loads(studio.root.clipboard_get()); self.assertEqual(len(result['removed']),2)
                buttons['Close'].invoke()
            finally: studio.root.destroy()

if __name__=='__main__': unittest.main()
