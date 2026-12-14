#!/usr/bin/env python3
"""Cache safeguards against active builds, replaced files and unexpected cache content.
All files live under a temporary fake home. Activity checks are mocked, never bypassed in production.
"""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

TOOL = Path(__file__).resolve().parent.parent / 'bin/disk_cleanup.py'
TMP = Path(tempfile.mkdtemp(prefix='dc-cache-test-')).resolve()
os.environ['DC_HOME'] = str(TMP)
spec = importlib.util.spec_from_file_location('dc', TOOL)
dc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dc)

class CacheTests(unittest.TestCase):
    def setUp(self):
        self.root = TMP / self.id().split('.')[-1]
        self.root.mkdir()
        self.ctx = dc.Ctx(True)
        self.ctx.options.builds_paused = True

    def file(self, name='ab' + '1'*62 + '-a'):
        p = self.root / 'ab' / name
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(b'x'*100)
        return p

    def test_go_cache_age_floor_cleans_while_go_programs_run(self):
        root=TMP/'gohome'/'go-build'; (root/'ab').mkdir(parents=True); (root/'README').write_text('x')
        old=root/'ab'/('ab'+'1'*62+'-a'); old.write_bytes(b'x'*100)
        fresh=root/'ab'/('ab'+'2'*62+'-d'); fresh.write_bytes(b'x'*100)
        self.ctx.cfg.set('paths','never','')
        self.ctx.cfg.set('limits','go_idle_hours','1')   # below the 2-hour minimum: 2 applies
        def aged(path, hours):
            # ctime cannot be set; shift the clock forward instead of moving file times back
            return time.time()+hours*3600
        busy=RuntimeError('go running')
        go=subprocess.CompletedProcess([],0,str(root)+'\n','')
        with patch.object(dc,'have',return_value=True), patch.object(dc,'run',return_value=go), \
             patch.object(dc,'ensure_idle',side_effect=busy), patch.object(dc,'HOME',TMP/'gohome'):
            # 90 minutes later: under the floor, nothing goes
            with patch.object(dc.time,'time',return_value=aged(old,1.5)):
                dc.step_caches(self.ctx)
            self.assertTrue(old.exists())
            # touch 'fresh' as a build would, then 2.5 hours later only 'old' is past the floor
            with patch.object(dc.time,'time',return_value=aged(old,2.5)):
                os.utime(fresh,(time.time()+2*3600,)*2)
                dc.step_caches(self.ctx)
            self.assertFalse(old.exists(), 'an entry unused past the floor must go even while Go runs')
            self.assertTrue(fresh.exists())
            # the recent-entry reset still needs idle builds
            self.ctx.options.idle_caches=True
            with patch.object(dc.time,'time',return_value=aged(old,5)):
                dc.step_caches(self.ctx)
            self.assertTrue(fresh.exists(), 'idle reset must refuse while builds run')

    def test_container_mount_ancestor_protects_child_without_overblocking_process_cwd(self):
        parent=dc.norm(str(self.root))
        child=str(self.root/'child')
        self.assertFalse(dc.path_busy(child,dc.InUsePaths({parent})))
        self.assertTrue(dc.path_busy(child,dc.InUsePaths({parent},{parent})))

    def test_container_listing_error_fails_closed(self):
        listing=''.join('n/tmp/open'+str(i)+'\n' for i in range(11))
        results=[subprocess.CompletedProcess([],0,listing,''), subprocess.CompletedProcess([],0,'info',''),subprocess.CompletedProcess([],1,'','denied')]
        with patch.object(dc,'have',return_value=True),patch.object(dc,'run',side_effect=results):
            with self.assertRaises(RuntimeError):dc.in_use_paths()

    def test_nested_never_glob_and_mount_detection(self):
        keep=self.root/'keep';keep.mkdir()
        self.ctx.cfg.set('paths','never',str(self.root/'*'))
        self.assertTrue(dc.path_protected(self.ctx,self.root))
        with patch.object(dc,'run',return_value=subprocess.CompletedProcess([],0,'disk on '+str(keep)+' (apfs, local)\n','')):
            self.assertTrue(dc.nested_mount(str(self.root)))

    def test_recent_age_prune_keeps_file_even_with_old_mtime(self):
        p = self.file()
        os.utime(p, (time.time()-48*3600,)*2)
        # ctime remains recent: a copied/restored cache must not appear idle.
        self.assertEqual(dc.go_cache_scan(self.root, 25*60)[0], [])
        self.assertIsNone(dc.remove_if_still_old(str(p),25*60))

    def test_idle_scan_only_recognizes_cache_hash_files(self):
        p = self.file()
        self.file('unknown.db')
        link = self.root/'ab'/('ab'+'2'*62+'-d')
        link.symlink_to(p)
        hard = self.root/'ab'/('ab'+'3'*62+'-a')
        os.link(p, hard)
        nested = self.root/'fuzz'; nested.mkdir(); (nested/'valuable').write_text('keep')
        self.assertEqual(dc.go_cache_scan(self.root,0)[0], []) # link count >1 keeps original too
        hard.unlink()
        entries,_=dc.go_cache_scan(self.root,0)
        self.assertEqual([x[0] for x in entries],[str(p)])

    def test_activity_change_aborts_and_journals_partial_removal(self):
        a=self.file(); b=self.file('ab'+'2'*62+'-d')
        entries=[(str(a),a.stat().st_size),(str(b),b.stat().st_size)]
        # First check is idle, second check before deletion catches a newly started build.
        with patch.object(dc,'ensure_idle',side_effect=[None,RuntimeError('new build')]):
            with self.assertRaises(RuntimeError): dc.clean_files(self.ctx,self.root,entries)
        self.assertTrue(a.exists());self.assertTrue(b.exists())
        with patch.object(dc,'ensure_idle',return_value=None):
            dc.clean_files(self.ctx,self.root,entries)
        self.assertFalse(a.exists());self.assertFalse(b.exists())
        journal=dc.STATE/(self.ctx.run_id+'-actions.jsonl')
        self.assertEqual([json.loads(x)['status'] for x in journal.read_text().splitlines()], ['intent','removed','intent','removed'])

    def test_replaced_and_symlinked_files_survive(self):
        p=self.file(); identity=dc.file_identity(p.stat()); p.unlink();p.write_bytes(b'new')
        self.assertIsNone(dc.remove_if_still_old(str(p),0,identity))
        p.unlink();target=self.root/'unique';target.write_text('keep');p.symlink_to(target)
        self.assertIsNone(dc.remove_if_still_old(str(p),0))
        self.assertEqual(target.read_text(),'keep')

    def test_unrelated_node_does_not_block_go_but_go_build_does(self):
        commands=subprocess.CompletedProcess([],0,'123 /runtime/node\n124 /tools/go\n','')
        arguments=subprocess.CompletedProcess([],0,'123 node unrelated-server.js\n124 go test ./...\n','')
        with patch.object(dc,'run',side_effect=[commands,arguments]):
            self.assertEqual(dc.process_activity({'go','compile','link'}), ['go'])
        commands=subprocess.CompletedProcess([],0,'123 /runtime/node\n','')
        with patch.object(dc,'run',side_effect=[commands,arguments]):
            self.assertEqual(dc.process_activity({'go','compile','link'}), [])

    def test_python_and_absolute_uv_package_launchers_are_active(self):
        for command, argv in [('/python/Python','/python/Python -m pip install pkg'),
                              ('/bin/python3.12','/bin/python3.12 /bin/pip3 install pkg'),
                              ('/opt/homebrew/bin/uv','/opt/homebrew/bin/uv pip install pkg'),
                              ('/opt/homebrew/bin/uv','/opt/homebrew/bin/uv --directory /project sync')]:
            commands=subprocess.CompletedProcess([],0,'123 '+command+'\n','')
            arguments=subprocess.CompletedProcess([],0,'123 '+argv+'\n','')
            with patch.object(dc,'run',side_effect=[commands,arguments]):
                self.assertTrue(dc.process_activity({'pip','pip3'}))

    def test_interrupted_unlink_leaves_durable_intent(self):
        p=self.file()
        with patch.object(dc,'ensure_idle',return_value=None), patch.object(dc,'remove_if_still_old',side_effect=SystemExit(130)):
            with self.assertRaises(SystemExit):dc.clean_files(self.ctx,self.root,[(str(p),100)])
        journal=dc.STATE/(self.ctx.run_id+'-actions.jsonl')
        self.assertEqual(json.loads(journal.read_text())['status'],'intent')

    def test_parallel_go_scan_error_aborts_instead_of_skipping_a_folder(self):
        for d in ('ab', 'cd'):
            (self.root/d).mkdir()
        (self.root/'cd'/('cd'+'0'*62+'-a')).write_bytes(b'x')
        os.chmod(self.root/'ab', 0)
        try:
            with self.assertRaises(PermissionError):
                dc.go_cache_scan(self.root, 0)
        finally:
            os.chmod(self.root/'ab', 0o755)

    def test_cache_journal_batches_but_worktree_records_sync_each_line(self):
        with patch.object(dc.os, 'fsync') as fsync:
            self.ctx.record(self.root/'f', 'intent', sync=False)
            self.assertEqual(fsync.call_count, 0, 'cache lines are synced in batches')
            self.ctx.record(self.root/'wt', 'intent', operation='retire-worktree')
            self.assertEqual(fsync.call_count, 1, 'a worktree line is synced before the removal')
            self.ctx.sync_journal()
            self.assertEqual(fsync.call_count, 1, 'nothing left unsynced')
        journal = dc.STATE/(self.ctx.run_id+'-actions.jsonl')
        self.assertEqual(len(journal.read_text().splitlines()), 2, 'every line reaches the file at once')

    def test_scheduled_run_skips_commands_unless_opted_in(self):
        self.ctx.scheduled = True
        self.ctx.cfg.set('commands', 'after_clean', 'touch '+str(self.root/'ran'))
        dc.step_commands(self.ctx)
        self.assertFalse((self.root/'ran').exists())
        self.ctx.cfg.set('commands', 'run_when_scheduled', 'yes')
        dc.step_commands(self.ctx)
        self.assertTrue((self.root/'ran').exists())

    def test_process_activity_fails_closed(self):
        with patch.object(dc,'run',return_value=subprocess.CompletedProcess([],1,'','denied')):
            with self.assertRaises(RuntimeError):dc.process_activity()
        with patch.object(dc,'run',return_value=subprocess.CompletedProcess([],0,'123 /usr/bin/node\n','')):
            self.assertEqual(dc.process_activity(),['node'])

    def test_nested_never_protects_parent(self):
        self.ctx.cfg.set('paths','never',str(self.root/'keep'))
        self.assertTrue(dc.path_protected(self.ctx,self.root))

    def test_idle_mode_requires_coordinated_pause_and_unknown_flags_fail(self):
        for args in [['--idle-caches'],['--wrong-flag']]:
            result=subprocess.run([sys.executable,str(TOOL),*args],env={**os.environ,'DC_HOME':str(TMP)},capture_output=True,text=True)
            self.assertEqual(result.returncode,2)

    def test_configured_commands_run_docker_and_runs_report_only(self):
        with patch.object(dc,'run',side_effect=AssertionError('no command allowed')):
            dc.step_docker(self.ctx);dc.step_runs(self.ctx)
        self.ctx.cfg.set('commands','after_clean','touch '+str(self.root/'ran'))
        dc.step_commands(self.ctx)
        self.assertTrue((self.root/'ran').exists(), 'a command in settings runs on Clean up')
        self.ctx.apply=False
        self.ctx.cfg.set('commands','after_preview','')
        dc.step_commands(self.ctx)

    def test_report_free_drop_and_manual_refresh_invalidate_sizes(self):
        path=self.root/'report';path.mkdir();(path/'file').write_bytes(b'x'*100)
        self.ctx.cfg.set('paths','report',str(path))
        calls=[]
        with patch.object(dc,'du_k',side_effect=lambda *p:calls.append(p) or 1),patch.object(dc,'free_k',return_value=30*1024*1024):
            dc.step_report(self.ctx); self.assertIn((path,),calls)
            calls.clear();dc.step_report(self.ctx);self.assertEqual(calls,[])
            self.ctx.options.refresh_report=True;dc.step_report(self.ctx);self.assertIn((path,),calls)
        self.ctx.options.refresh_report=False;calls.clear()
        for free in [25,20]:
            with patch.object(dc,'du_k',side_effect=lambda *p:calls.append(p) or 1),patch.object(dc,'free_k',return_value=free*1024*1024):
                dc.step_report(self.ctx);self.assertEqual(calls,[])
        with patch.object(dc,'du_k',side_effect=lambda *p:calls.append(p) or 1),patch.object(dc,'free_k',return_value=15*1024*1024):
            dc.step_report(self.ctx);self.assertIn((path,),calls)

if __name__=='__main__':
    try:unittest.main()
    finally:shutil.rmtree(TMP)
