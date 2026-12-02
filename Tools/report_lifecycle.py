"""Conservative report retention. Never operates on source or canonical evidence.
Manual preview/apply is scoped to ignored files, exact names, complete report pairs.
Automatic retention is limited to new, explicitly managed Scout export pairs.
"""
from __future__ import annotations
import json
import os
import re
import stat
from collections import defaultdict
from dataclasses import dataclass, asdict
from pathlib import Path
from datetime import datetime, timezone
from Tools.storage_audit import _git_classification, _linked, scan_storage
from Scout.session_export import render_session_text

STAMP = r'\d{8}_\d{6}'
SCOUT = re.compile(r'scout_session_log_(\d{8}T\d{12}Z)\.(json|txt)\Z', re.ASCII)
FAMILIES = {
    'repository_review': ('repository_review','shim_inventory','duplicate_basename_report'),
    'repository_audit': ('repository_audit',),
    'repository_decisions': ('repository_decision_lock','claude_repository_audit_brief'),
    'repository_governance': ('repository_governance','repository_governance_inventory','repository_governance_summary','repository_architecture_governance','repository_architecture_review_queue','repository_duplicate_audit','repository_cleanup_recommendations','consensus_repository_cleanup'),
    'repository_cleanup': ('repository_safe_cleanup',),
    'release_hygiene': ('release_hygiene',),
}
CATEGORIES = ('scout_exports','repository_reports','preview_reports','release_hygiene','validation_samples')
DEFAULTS = {'scout_exports':5,'repository_reports':3,'preview_reports':3,'release_hygiene':5,'validation_samples':1}

@dataclass(frozen=True)
class Candidate:
    path: str
    category: str
    size: int
    fingerprint: tuple
    group: str
    action: str = "remove"
    reason: str = "eligible"


def fingerprint(st):
    # Windows fstat can report zero inode/dev, and st_ctime is creation time.
    # Path metadata is compared using the same API at both ends.
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def safe_file(root, rel):
    p=Path(root)/rel
    if Path(rel).is_absolute() or '..' in Path(rel).parts or not Path(rel).parts or Path(rel).parts[0]!='Reports':
        raise ValueError('outside report scope')
    for parent in [root,*[x for x in reversed(p.parents) if x!=root and root in x.parents]]:
        st=parent.lstat()
        if _linked(st) or not stat.S_ISDIR(st.st_mode): raise ValueError('linked directory')
    st=p.lstat()
    if _linked(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1: raise ValueError('linked or special file')
    return p,st


def pinned(root, rel):
    p=root/rel
    # A sidecar pins the entire generation (either extension), even if empty.
    return any(os.path.lexists(str(x)) for x in (Path(str(p)+'.pin'), p.with_suffix('.pin')))


def read_json(root, rel):
    p, before=safe_file(root,rel)
    with p.open('r',encoding='utf-8') as f:
        data=json.load(f)
    if fingerprint(safe_file(root,rel)[1]) != fingerprint(before): raise ValueError('changed during read')
    return data


def journal_turns(root):
    rel='Reports/scout_session_turns.jsonl'; p,before=safe_file(root,rel)
    turns={}
    with p.open('r',encoding='utf-8') as f:
        for line in f:
            e=json.loads(line); key=e.get('id')
            if not isinstance(key,str) or not key: raise ValueError('invalid journal ID')
            if e.get('kind')=='turn' and isinstance(e.get('turn'),dict) and e['turn'].get('journal_id')==key:
                if key in turns: raise ValueError('duplicate journal ID')
                turns[key]=e['turn']
            elif e.get('kind')=='visible' and key in turns:
                turns[key]['user_visible_text']=str(e.get('text') or '')
            else: raise ValueError('unknown journal event')
    if fingerprint(safe_file(root,rel)[1])!=fingerprint(before): raise ValueError('journal changed')
    return turns, fingerprint(before)


def scout_coverage_reason(root, paths, turns):
    """Explain the existing strict journal coverage gate without weakening it."""
    if len(paths)!=2 or {Path(x).suffix for x in paths}!={'.txt','.json'}:
        return 'incomplete_pair'
    if turns is None:
        return 'journal_unavailable_or_invalid'
    try:
        payload=read_json(root,next(x for x in paths if x.endswith('.json')))
        if not isinstance(payload,dict): return 'unsupported_json_format'
        records=payload.get('turns'); count=payload.get('turn_count')
        if not isinstance(records,list) or not records or count!=len(records): return 'unsupported_json_format'
        seen=set()
        for item in records:
            key=item.get('journal_id') if isinstance(item,dict) else None
            if not isinstance(key,str) or not key: return 'missing_journal_id'
            if key in seen: return 'duplicate_journal_id'
            if key not in turns: return 'turn_not_in_journal'
            seen.add(key)
            current=turns[key]
            if item!=current and not (not item.get('user_visible_text') and {**item,'user_visible_text':current.get('user_visible_text','')}==current):
                return 'historical_record_variant'
        rel=next(x for x in paths if x.endswith('.txt'))
        p,before=safe_file(root,rel)
        actual=p.read_text(encoding='utf-8')
        expected=render_session_text(payload).replace('\r\n','\n').replace('\r','\n')
        if fingerprint(safe_file(root,rel)[1])!=fingerprint(before): return 'source_changed'
        if actual!=expected: return 'historical_text_variant'
        return 'journal_verified'
    except (OSError,ValueError,TypeError,AttributeError,KeyError,UnicodeError):
        return 'legacy_format_or_read_error'


def scout_covered(root, paths, turns):
    return scout_coverage_reason(root,paths,turns)=='journal_verified'


def classify(rel):
    p=Path(rel); parts=p.parts
    if not parts or parts[0]!="Reports" or p.is_absolute() or ".." in parts: return None
    if len(parts)==2 and (m:=SCOUT.fullmatch(p.name)):
        return 'scout_exports','scout',m[1]
    if len(parts)==3 and parts[1]=='execution_trace_validation_tmp' and (m:=re.fullmatch(r'(trace_[0-9a-f]{16})\.json',p.name)):
        return 'validation_samples','execution_trace_validation_tmp',m[1]
    if len(parts)!=3 or parts[1] not in FAMILIES: return None
    folder=parts[1]
    for family in FAMILIES[folder]:
        m=re.fullmatch(re.escape(family)+'_('+STAMP+r')\.(json|md|csv)',p.name,re.ASCII)
        if m:
            cat='preview_reports' if family in ('repository_safe_cleanup','consensus_repository_cleanup') else 'release_hygiene' if folder=='release_hygiene' else 'repository_reports'
            return cat,folder+'/'+family,m[1]
    return None


def groups(root):
    result=defaultdict(lambda:defaultdict(list))
    for folder in ('Reports','Reports/execution_trace_validation_tmp',*[f'Reports/{x}' for x in FAMILIES]):
        p=root/folder
        try:
            if _linked(p.lstat()) or _linked((root/'Reports').lstat()) or not p.is_dir(): continue
            for child in p.iterdir():
                rel=child.relative_to(root).as_posix(); match=classify(rel)
                if match: result[match[:2]][match[2]].append(rel)
        except OSError: continue
    return result


def is_preview_receipt(data):
    if not isinstance(data,dict) or data.get('applied') is not False or data.get('removed'):
        return False
    actions=data.get('actions',[])
    return isinstance(actions,list) and all(isinstance(x,dict) and str(x.get('status','')).lower() not in ('applied','removed','deleted','completed') for x in actions)


def verified_validation_sample(root, rel):
    from Core.execution_trace import sample_execution_trace
    data=read_json(root,rel)
    if not isinstance(data,dict) or data.get('trace_id')!=Path(rel).stem or data.get('status')!='pass' or data.get('metadata',{}).get('sample') is not True:
        return False
    volatile={'trace_id','created_at','completed_at','started_at','finished_at','duration_ms','version'}
    def normalized(value):
        if isinstance(value,dict): return {k:normalized(v) for k,v in value.items() if k not in volatile}
        if isinstance(value,(list,tuple)): return [normalized(v) for v in value]
        return value
    return normalized(data)==normalized(sample_execution_trace().to_dict())


def generation_order(root, category, generations):
    if category!='validation_samples': return sorted(generations.items(),reverse=True)
    def key(item):
        try: return (safe_file(root,item[1][0])[1].st_mtime_ns,item[0])
        except (OSError,ValueError): return (0,item[0])
    return sorted(generations.items(),key=key,reverse=True)


def _unclassified_summary(root):
    """Metadata only; never follow linked directories or classify unknowns for deletion."""
    from Tools.legacy_report_archive import ARCHIVE
    result=defaultdict(lambda:{'files':0,'bytes':0})
    folder=root/'Reports'
    try:
        if _linked(folder.lstat()) or not folder.is_dir(): return {}
        for directory, dirs, names in os.walk(folder,followlinks=False):
            base=Path(directory)
            safe_dirs=[]
            for name in dirs:
                try:
                    st=(base/name).lstat()
                    if not _linked(st) and stat.S_ISDIR(st.st_mode): safe_dirs.append(name)
                except OSError: continue
            dirs[:]=safe_dirs
            for name in names:
                p=base/name; rel=p.relative_to(root).as_posix()
                if classify(rel): continue
                try:
                    st=p.lstat()
                    if _linked(st) or not stat.S_ISREG(st.st_mode): continue
                except OSError: continue
                reason='canonical_journal' if rel=='Reports/scout_session_turns.jsonl' else 'legacy_archive' if base==folder and ARCHIVE.fullmatch(name) else 'unclassified_or_protected_report'
                result[reason]['files']+=1; result[reason]['bytes']+=st.st_size
    except OSError: pass
    return dict(result)


def preview(root, *, selected=CATEGORIES, retention=None, archive_legacy=False, progress=lambda _:None):
    root=Path(root).absolute(); retention={**DEFAULTS,**(retention or {})}
    if any(type(retention[k]) is not int or not 1<=retention[k]<=100 for k in CATEGORIES): raise ValueError('Retention must be 1–100')
    if type(archive_legacy) is not bool: raise ValueError('archive option must be boolean')
    if _linked(root.lstat()): raise ValueError('linked workspace')
    selected=list(selected)
    if len(set(selected))!=len(selected) or any(x not in CATEGORIES for x in selected): raise ValueError('unknown report category')
    allgroups=groups(root); paths=[x for generations in allgroups.values() for files in generations.values() for x in files]
    tracked, ignored, git_status=_git_classification(root,paths)
    plan=[]; skipped=defaultdict(int); retained=defaultdict(lambda:{'files':0,'bytes':0}); scout=[]; journal=None; jfp=None
    if git_status!='available': return {'status':'blocked_git_unavailable','candidates':[], 'bytes':0,'skipped':{},'retention':retention,'selected':selected,'journal_fingerprint':None,'archive_legacy':archive_legacy,'archive_source_bytes':0,'direct_remove_bytes':0,'retained_summary':{},'scout_generations':[]}
    if 'scout_exports' in selected:
        try: journal,jfp=journal_turns(root)
        except (OSError,ValueError,TypeError,AttributeError): skipped['journal_unavailable_or_invalid']+=1
    def report(category,family,stamp,files,reason,action):
        size=0
        for rel in files:
            try: size+=safe_file(root,rel)[1].st_size
            except (OSError,ValueError): pass
        if action=='retain':
            row=retained[category+'/'+reason]; row['files']+=len(files); row['bytes']+=size
        if category=='scout_exports':
            scout.append({'generation':stamp,'action':action,'reason':reason,'files':len(files),'bytes':size})
    for (category,family), generations in sorted(allgroups.items()):
        for index,(stamp,files) in enumerate(generation_order(root,category,generations)):
            if category not in selected:
                report(category,family,stamp,files,'not_selected','retain'); continue
            if index<retention[category]:
                skipped['recent']+=len(files); report(category,family,stamp,files,'recent','retain'); continue
            reason='eligible'; action='remove'
            try:
                if any(x in tracked or x not in ignored for x in files): reason='git_protected'; raise ValueError(reason)
                if any(pinned(root,x) for x in files): reason='pinned'; raise ValueError(reason)
                reason='linked_or_unavailable'; snapshots=[safe_file(root,x)[1] for x in files]
                if category=='scout_exports':
                    reason=scout_coverage_reason(root,files,journal)
                    if reason!='journal_verified':
                        if archive_legacy and reason not in ('incomplete_pair','source_changed') and len(files)==2 and {Path(x).suffix for x in files}=={'.json','.txt'}:
                            # Archive preserves exact original bytes and all variants; it does
                            # not authorize direct deletion or modify journal semantics.
                            action='archive'
                        else: raise ValueError(reason)
                elif category=='validation_samples':
                    reason='unverified_validation_sample'
                    if len(files)!=1 or not verified_validation_sample(root,files[0]): raise ValueError(reason)
                    reason='eligible'
                elif category=='preview_reports':
                    reason='actual_or_unknown_cleanup_receipt'
                    js=[x for x in files if x.endswith('.json')]
                    if len(js)!=1 or not is_preview_receipt(read_json(root,js[0])): raise ValueError(reason)
                    reason='eligible'
                if any(fingerprint(safe_file(root,x)[1])!=fingerprint(st) for x,st in zip(files,snapshots)):
                    reason='source_changed'; raise ValueError(reason)
                plan.extend(Candidate(x,category,st.st_size,fingerprint(st),family+':'+stamp,action,reason) for x,st in zip(files,snapshots))
                if category=='scout_exports': report(category,family,stamp,files,reason,action)
            except (OSError,ValueError,TypeError,AttributeError,KeyError):
                skipped['protected_or_unverified']+=len(files); report(category,family,stamp,files,reason,'retain')
            if index%10==0: progress(f'{family}: checked {index+1}/{len(generations)} generations')
    return {'status':'ready','candidates':[asdict(x) for x in plan], 'bytes':sum(x.size for x in plan),'skipped':dict(skipped),'retention':retention,'selected':selected,'journal_fingerprint':jfp,
            'archive_legacy':archive_legacy,'archive_source_bytes':sum(x.size for x in plan if x.action=='archive'),'direct_remove_bytes':sum(x.size for x in plan if x.action=='remove'),
            'retained_summary':{**dict(retained),**_unclassified_summary(root)},'scout_generations':scout}


def apply(root, plan, *, approved=False, progress=lambda _:None):
    if not approved or plan.get('status')!='ready': raise ValueError('approved preview required')
    root=Path(root).absolute(); removed=[]; skipped=[]
    from Tools import legacy_report_archive as legacy
    # Recompute allowlist, retention, pin, journal and fingerprints. Only the
    # exact intersection with the reviewed plan is eligible; no new candidates.
    fresh=preview(root,selected=plan['selected'],retention=plan['retention'],archive_legacy=plan.get('archive_legacy',False),progress=progress)
    if fresh['status']!='ready': raise ValueError('fresh preview blocked')
    fresh_by={x['path']:x for x in fresh['candidates']}; grouped=defaultdict(list); fresh_groups=defaultdict(list)
    for x in fresh['candidates']: fresh_groups[x['group']].append(x['path'])
    for x in plan['candidates']: grouped[x['group']].append(x)
    paths=[x['path'] for x in plan['candidates']]
    tracked,ignored,status=_git_classification(root,paths)
    if status!='available': raise ValueError('Git classification unavailable')
    def valid_group(group,items):
        if sorted(x['path'] for x in items)!=sorted(fresh_groups[group]): raise ValueError('incomplete or changed group')
        if any(x['path'] not in ignored or x['path'] in tracked or fresh_by.get(x['path'])!=x for x in items): raise ValueError('preview changed')
        for x in items:
            if pinned(root,x['path']) or fingerprint(safe_file(root,x['path'])[1])!=tuple(x['fingerprint']): raise ValueError('file changed')
    receipt='Reports/report_cleanup_receipt_'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')+'.json'
    # Persist approved exact paths before deletion. This is metadata only, not a full backup.
    pending={'schema':'athena.report_cleanup.v1','status':'approved_pending','approved_paths':[{'path':x['path'],'bytes':x['size'],'action':x.get('action','remove')} for x in plan['candidates']]}
    atomic_json(root,receipt,pending)
    before=scan_storage(root,hash_duplicates=False)['totals']
    archive=None; archive_info=None; archive_error=None; archive_items=[]
    for group,items in grouped.items():
        if any(x.get('action')=='archive' for x in items):
            try:
                valid_group(group,items)
                if not all(x.get('action')=='archive' for x in items): raise ValueError('mixed archival group')
                archive_items.extend(items)
            except (OSError,ValueError,TypeError): skipped.extend(x['path'] for x in items)
    if archive_items:
        try:
            archive=legacy.create_archive(root,archive_items,progress=progress)
            archive_info={k:v for k,v in archive.items() if k not in ('hashes','fingerprint')}
            # A durable receipt identifies the verified archive before any
            # originals can be retired. Failure to write it blocks deletion.
            atomic_json(root,receipt,{**pending,'verified_archive':archive_info})
        except Exception as exc:
            archive=None; archive_error=type(exc).__name__
    # Recheck Git after archive creation, not only before a potentially long I/O operation.
    tracked,ignored,status=_git_classification(root,paths+([archive['path']] if archive else []))
    if status!='available': raise ValueError('Git classification unavailable after archival')
    for group,items in grouped.items():
        try:
            valid_group(group,items)
            archival=any(x.get('action')=='archive' for x in items)
            if archival:
                if not archive or not all(x.get('action')=='archive' and x['path'] in archive['hashes'] for x in items): raise ValueError('verified archive required')
                if archive['path'] in tracked or archive['path'] not in ignored: raise ValueError('archive Git protected')
                if fingerprint(safe_file(root,archive['path'])[1])!=archive['fingerprint']: raise ValueError('archive changed')
                # Compare each actual original with the verified reconstruction,
                # not merely with its earlier stat or journal identifiers.
                for x in items:
                    if legacy.source_hash(root,x)!=archive['hashes'][x['path']]: raise ValueError('source bytes changed')
            elif any(x['category']=='scout_exports' for x in items):
                if fingerprint(safe_file(root,'Reports/scout_session_turns.jsonl')[1])!=fresh['journal_fingerprint']: raise ValueError('journal changed')
            for x in items:
                if pinned(root,x['path']) or fingerprint(safe_file(root,x['path'])[1])!=tuple(x['fingerprint']): raise ValueError('file changed')
            for x in items:
                p,st=safe_file(root,x['path'])
                if fingerprint(st)!=tuple(x['fingerprint']) or pinned(root,x['path']): raise ValueError('file changed')
                if archival and fingerprint(safe_file(root,archive['path'])[1])!=archive['fingerprint']: raise ValueError('archive changed')
                p.unlink(); removed.append({'path':x['path'],'bytes':x['size'],'action':x.get('action','remove')})
        except (OSError,ValueError,TypeError): skipped.extend(x['path'] for x in items if not any(r['path']==x['path'] for r in removed))
    after=scan_storage(root,hash_duplicates=False)['totals']
    skipped=list(dict.fromkeys(skipped))
    result={'schema':'athena.report_cleanup.v1','status':'completed_with_skips' if skipped or archive_error else 'complete','before':before,'after':after,'removed':removed,'removed_logical_bytes':sum(x['bytes'] for x in removed),'skipped':skipped,'generated_utc':datetime.now(timezone.utc).isoformat(),'receipt_path':receipt,'measurement_note':'Before/after include the pending receipt; final receipt size may differ. Logical bytes are not allocated disk bytes.',
            'verified_archive':archive_info,'archive_error':archive_error,'archived_source_bytes':sum(x['bytes'] for x in removed if x['action']=='archive'),'net_measured_logical_bytes':before['logical_bytes']-after['logical_bytes']}
    try: atomic_json(root,receipt,result)
    except (OSError,ValueError): result['receipt_warning']='Final receipt could not be saved; pending manifest retained if available.'
    return result

# Persistent policy lives under the ignored Reports root. Existing legacy files
# are never auto-pruned: only newly created, recorded generations are managed.
POLICY_FILE='Reports/report_retention_policy.json'
STATE_FILE='Reports/scout_export_lifecycle.json'


def _read_optional(root, rel, fallback):
    if not os.path.lexists(str(root/rel)): return fallback
    return read_json(root,rel)


def load_policy(root):
    root=Path(root).absolute()
    value=_read_optional(root,POLICY_FILE,{})
    if not isinstance(value,dict): raise ValueError('invalid retention policy')
    counts={**DEFAULTS,**value.get('retention',{})}
    if any(type(counts[k]) is not int or not 1<=counts[k]<=100 for k in CATEGORIES): raise ValueError('invalid retention policy')
    return {'retention':{k:counts[k] for k in CATEGORIES},'automatic_new_scout_exports':value.get('automatic_new_scout_exports',True) is True,
            'automatic_new_routine_reports':value.get('automatic_new_routine_reports',True) is True}


def atomic_json(root, rel, value):
    root=Path(root).absolute(); p=root/rel; parent=p.parent
    if parent!=root/'Reports' or _linked(root.lstat()): raise ValueError('invalid state path')
    parent.mkdir(exist_ok=True)
    if _linked(parent.lstat()) or not parent.is_dir(): raise ValueError('linked Reports root')
    if os.path.lexists(str(p)): safe_file(root,rel)
    import tempfile
    fd,name=tempfile.mkstemp(prefix='.retention-',suffix='.tmp',dir=parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            json.dump(value,f,ensure_ascii=False,indent=2); f.flush(); os.fsync(f.fileno())
        os.replace(name,p)
    finally:
        if os.path.exists(name): os.unlink(name)


def save_policy(root, retention, automatic, automatic_routine=True):
    if set(retention)!=set(CATEGORIES) or any(type(x) is not int or not 1<=x<=100 for x in retention.values()): raise ValueError('invalid retention counts')
    atomic_json(root,POLICY_FILE,{'retention':retention,'automatic_new_scout_exports':bool(automatic),'automatic_new_routine_reports':bool(automatic_routine)})


def export_state(root):
    state=_read_optional(Path(root).absolute(),STATE_FILE,{'last_exported_id':None,'managed':[]})
    if not isinstance(state,dict) or not isinstance(state.get('managed'),list): raise ValueError('invalid export state')
    return state


def record_scout_export(root, paths, last_id):
    """Called after both files are complete. No legacy exports are auto-pruned."""
    root=Path(root).absolute(); rels=[Path(p).relative_to(root).as_posix() for p in paths]
    if len(rels)!=2 or not all(classify(x) and classify(x)[0]=='scout_exports' for x in rels) or len({classify(x)[2] for x in rels})!=1: raise ValueError('invalid export pair')
    state=export_state(root); policy=load_policy(root)
    state['last_exported_id']=last_id
    managed=[item for item in state['managed'] if isinstance(item,dict) and isinstance(item.get('paths'),list) and any(os.path.lexists(str(root/p)) for p in item['paths'] if isinstance(p,str))]
    managed.append({'paths':rels,'fingerprints':[list(fingerprint(safe_file(root,x)[1])) for x in rels]})
    state['managed']=managed
    # Record cursor and pair first; no prune if persistence fails.
    atomic_json(root,STATE_FILE,state)
    if not policy['automatic_new_scout_exports']: return 0
    old=managed[:-policy['retention']['scout_exports']]
    if not old: return 0
    allpaths=[p for item in old for p in item['paths'] if isinstance(p,str) and classify(p) and classify(p)[0]=='scout_exports']
    tracked,ignored,status=_git_classification(root,allpaths)
    if status!='available': return 0
    turns,jfp=journal_turns(root); count=0; removed=[]
    for item in old:
        paths=item['paths']
        try:
            if len(paths)!=2 or not all(isinstance(x,str) and classify(x) and classify(x)[0]=='scout_exports' and x in ignored and x not in tracked and not pinned(root,x) for x in paths): continue
            if len({classify(x)[2] for x in paths})!=1 or len(item['fingerprints'])!=2: continue
            if any(list(fingerprint(safe_file(root,x)[1]))!=fp for x,fp in zip(paths,item['fingerprints'])): continue
            if not scout_covered(root,paths,turns): continue
            if fingerprint(safe_file(root,'Reports/scout_session_turns.jsonl')[1])!=jfp: continue
            for x,fp in zip(paths,item['fingerprints']):
                p,s=safe_file(root,x)
                if pinned(root,x) or list(fingerprint(s))!=fp: raise ValueError('changed export')
                p.unlink(); count+=1
            removed.append(item)
        except (OSError,ValueError,TypeError,KeyError,AttributeError): continue
    state['managed']=[x for x in managed if x not in removed]
    atomic_json(root,STATE_FILE,state)
    return count


def record_routine_reports(root, paths):
    """Bound newly generated routine report families, never historic or applied receipts.

    The writer passes only files it has just successfully written. Unknown paths,
    external output directories, decision-lock records and failures are not auto-managed.
    Each family has its own ignored state file; losing the state only reduces cleanup.
    """
    try:
        root=Path(root).absolute(); grouped=defaultdict(list)
        policy=load_policy(root)
        for path in paths:
            try: rel=Path(path).absolute().relative_to(root).as_posix()
            except ValueError: continue
            m=classify(rel)
            if m and m[0]!='scout_exports' and not m[1].startswith('repository_decisions/'):
                grouped[m].append(rel)
        removed=0
        for (category,family,stamp),files in grouped.items():
            # Actual cleanup receipts, failure reports, incomplete previews are protected.
            json_files=[x for x in files if x.endswith('.json')]
            if category=='preview_reports' and (len(json_files)!=1 or not is_preview_receipt(read_json(root,json_files[0]))): continue
            if any(isinstance(data,dict) and str(data.get('status','')).lower() in ('fail','failed','error') for data in (read_json(root,x) for x in json_files)): continue
            tracked,ignored,git_status=_git_classification(root,files)
            if git_status!='available' or any(x not in ignored or x in tracked or pinned(root,x) for x in files): continue
            relstate='Reports/.retention_'+family.replace('/','_')+'.json'
            state=_read_optional(root,relstate,{'managed':[]})
            if not isinstance(state,dict) or not isinstance(state.get('managed'),list): continue
            managed=[x for x in state['managed'] if isinstance(x,dict) and isinstance(x.get('stamp'),str) and isinstance(x.get('paths'),list) and x['stamp']!=stamp]
            managed.append({'stamp':stamp,'paths':files,'fingerprints':[list(fingerprint(safe_file(root,x)[1])) for x in files]})
            managed.sort(key=lambda x:x['stamp']); state['managed']=managed
            atomic_json(root,relstate,state)
            if not policy['automatic_new_routine_reports']: continue
            old=managed[:-policy['retention'][category]]; retired=[]
            if not old: continue
            candidates=[p for item in old for p in item['paths'] if isinstance(p,str) and classify(p) and classify(p)[:2]==(category,family)]
            tracked,ignored,git_status=_git_classification(root,candidates)
            if git_status!='available': continue
            for item in old:
                try:
                    paths0=item['paths']; fps=item['fingerprints']
                    if not paths0 or len(paths0)!=len(fps) or not all(isinstance(x,str) and classify(x)==(category,family,item['stamp']) for x in paths0): continue
                    if not any(os.path.lexists(str(root/x)) for x in paths0): retired.append(item); continue
                    if any(x not in ignored or x in tracked or pinned(root,x) or list(fingerprint(safe_file(root,x)[1]))!=fp for x,fp in zip(paths0,fps)): continue
                    if category=='preview_reports':
                        js=[x for x in paths0 if x.endswith('.json')]
                        if len(js)!=1 or not is_preview_receipt(read_json(root,js[0])): continue
                    if any(isinstance(data,dict) and str(data.get('status','')).lower() in ('fail','failed','error') for data in (read_json(root,x) for x in paths0 if x.endswith('.json'))): continue
                    for x,fp in zip(paths0,fps):
                        p,st=safe_file(root,x)
                        if pinned(root,x) or list(fingerprint(st))!=fp: raise ValueError('changed report')
                        p.unlink(); removed+=1
                    retired.append(item)
                except (OSError,ValueError,TypeError,KeyError,AttributeError): continue
            state['managed']=[x for x in managed if x not in retired]
            atomic_json(root,relstate,state)
        return removed
    except (OSError,ValueError,TypeError,KeyError,AttributeError):
        # The report itself is authoritative for this operation. Failure of a
        # retention observation must not fail the diagnostic or destroy its output.
        return 0
