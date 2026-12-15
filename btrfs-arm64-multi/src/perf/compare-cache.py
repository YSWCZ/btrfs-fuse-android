#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Summarize a matched r8/r9 matrix, keeping ordinary timing and debug apart."""
import argparse
import gzip
import json
from pathlib import Path
import statistics


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--inputs',type=Path,required=True)
    p.add_argument('--prefix',default='delivered')
    p.add_argument('--archive',type=Path,required=True)
    p.add_argument('--summary',type=Path,required=True)
    a=p.parse_args()
    runs=[json.loads(p.read_text()) for p in sorted(a.inputs.glob(a.prefix+'-[0-9][0-9]-*.json'))]
    assert len(runs)==18
    groups=[]
    hashes={}
    for label in ('r8','r9'):
        selected=[r for r in runs if f'-{label}-' in r['label']]
        assert len(selected)==9
        digest={r['driver_sha256'] for r in selected}
        assert len(digest)==1
        hashes[label]=digest.pop()
        for clients in (1,4,8):
            group=[r for r in selected if r['clients']==clients]
            assert len(group)==3
            phases={}
            for name in group[0]['phases']:
                rows=[r['phases'][name] for r in group]
                phases[name]={
                    'median_operations_s':statistics.median(x['operations_s'] for x in rows),
                    'min_operations_s':min(x['operations_s'] for x in rows),
                    'max_operations_s':max(x['operations_s'] for x in rows),
                    'median_driver_cpu_s':statistics.median(x['driver_cpu_s'] for x in rows),
                    'median_client_p95_us':statistics.median(x['latency']['p95_us'] for x in rows)}
            groups.append({'driver':label,'clients':clients,'runs':[r['label'] for r in group],
                           'phases':phases})
    assert all(r['all_files_remount_verified'] and not r['diagnostic'] for r in runs)
    assert all(r['files']==1536 and r['image_MiB']==4096 and r['memory_MiB']==256 for r in runs)
    debug=[json.loads(p.read_text()) for p in sorted(a.inputs.glob(a.prefix+'-debug-*.json'))]
    for r in debug:
        phase=r['phases']['read_reopen']['fuse_requests']
        assert phase['OPEN']==6144 and phase['RELEASE']==6144
        assert phase.get('READ',0)==(0 if r['options']=='cache_reads=1' else 6144)
        assert r['all_files_remount_verified']
    ranges={}
    for r in runs:
        for state in [r['host_before'],r['host_after']]+[p['host_after'] for p in r['phases'].values()]:
            for key,value in state.items():
                if not isinstance(value,dict):continue
                for field in ('scaling_max_freq','capacity','temp'):
                    try:n=int(value[field])
                    except (ValueError,KeyError):continue
                    lo,hi=ranges.get(f'{key}/{field}',(n,n))
                    ranges[f'{key}/{field}']=[min(lo,n),max(hi,n)]
    summary={'scope':'Userspace FUSE/LKL; disposable tmpfs images; cache_reads opt-in.',
             'driver_sha256':hashes,'timing_runs':len(runs),'timing_groups':groups,
             'all_files_remount_verified':True,'environment_ranges':ranges,
             'max_driver_Swap_KiB':max(p['driver_Swap_KiB'] for r in runs for p in r['phases'].values()),
             'protocol_counts':[{k:r[k] for k in ('label','clients','options','driver_sha256','phases')} for r in debug]}
    a.summary.write_text(json.dumps(summary,indent=2)+'\n')
    a.archive.write_bytes(gzip.compress(json.dumps({'summary':summary,'runs':runs,'debug':debug},
                                                   separators=(',',':')).encode(),mtime=0))
    print(json.dumps({'timing_runs':len(runs),'debug_runs':len(debug),'sha256':hashes}))


if __name__=='__main__':main()
