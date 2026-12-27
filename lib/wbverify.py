from __future__ import annotations;import contextlib;import hashlib;import json;import os;import posixpath;import re;import shlex;import shutil;import stat;import subprocess;import sys;import tempfile;import threading;import time;from pathlib import Path;from typing import Any,Callable,Dict,List,Optional,Set,Tuple
try:import fcntl
except ImportError:fcntl=None
import wbconf;NL=chr(10);HOOK_MARKER="# factorio-workbench-managed-pre-push-v1";PASSTHROUGH_MARKER="# factorio-workbench-managed-passthrough-v1";ZERO_OID_RX=re.compile(r"^(?:0{40}|0{64})$");SHA256_LINE_RX=re.compile(r"^([0-9a-fA-F]{64})(?: [ *]|\s+)(.+)$");PROTECTED_REFS=("refs/heads/main","refs/heads/master","main","master");PASSTHROUGH_CLIENT_HOOKS=("applypatch-msg","pre-applypatch","post-applypatch","pre-commit","pre-merge-commit","prepare-commit-msg","commit-msg","post-commit","pre-rebase","post-checkout","post-merge","pre-receive","update","post-receive","post-update","reference-transaction","pre-auto-gc","post-rewrite","sendemail-validate","post-index-change",);SIGNATURE_SIDECAR_SUFFIXES=(".asc",".sig",".gpg",".pgp",".minisig",".ots",".pem",".crt",".cer",".der",".p7s",".cms",".pub",".dsse",".bundle",)
def is_manifest_filename(basename:str)->Optional[str]:
 a=basename.lower()
 if a.endswith(SIGNATURE_SIDECAR_SUFFIXES):return None
 if basename=="SHA256SUMS" or basename.startswith(("SHA256SUMS.","SHA256SUMS-","SHA256SUMS_")):return "sha256sums"
 if basename.endswith("glb_manifest.json")or basename=="ARCHIVE_MANIFEST.json":return "json_manifest"
 return None
def normalize_manifest_relpath(raw_rel:str)->Optional[str]:
 if not isinstance(raw_rel,str):return None
 s=raw_rel.strip("\r\n")
 if not s or "\x00" in s or "\\" in s or s.startswith("/"):return None
 if re.match(r"^[A-Za-z]:",s):return None
 while s.startswith("./"):s=s[2:]
 if not s or s.startswith("/"):return None
 a=s.split("/")
 if any(b in("",".","..")for b in a):return None
 return "/".join(a)
def _no_replace_env():
 a=wbconf.scrub_git_context_env();a['GIT_NO_REPLACE_OBJECTS']='1';return a
def resolve_worktree_toplevel(repo:str,timeout:float=5.0)->Optional[str]:
 try:
  r=subprocess.run(['git','--no-replace-objects','-C',repo,'rev-parse','--show-toplevel'],capture_output=True,text=True,env=_no_replace_env(),timeout=timeout)
  if r.returncode==0 and r.stdout.strip():return os.path.realpath(r.stdout.strip())
 except(OSError,subprocess.SubprocessError):pass
 return None
def resolve_commit_oid(repo:str,rev:str="HEAD",timeout:float=5.0)->Optional[str]:
 a=(rev or "").strip()
 if not a or a.startswith("-"):return None
 try:
  r=subprocess.run(["git","--no-replace-objects","-C",repo,"rev-parse","--verify","--quiet","--end-of-options",f"{a}^{{commit}}"],capture_output=True,text=True,env=_no_replace_env(),timeout=timeout,)
  if r.returncode==0 and r.stdout.strip():return r.stdout.strip()
 except(OSError,subprocess.SubprocessError):pass
 return None
def resolve_tree_oid(repo:str,rev:str="HEAD",timeout:float=10.0)->Optional[str]:
 try:
  r=subprocess.run(["git","--no-replace-objects","-C",repo,"rev-parse","--verify","--quiet",f"{rev}^{{tree}}"],capture_output=True,text=True,env=_no_replace_env(),timeout=timeout,)
  if r.returncode==0 and r.stdout.strip():return r.stdout.strip()
 except(OSError,subprocess.SubprocessError):pass
 return None
def parse_ls_tree_rz(repo:str,rev:str,timeout:float=20.0)->Optional[Dict[str,Tuple[str,str,str]]]:
 try:r=subprocess.run(['git','--no-replace-objects','-C',repo,'ls-tree','--full-tree','-rz',rev],capture_output=True,text=False,env=_no_replace_env(),timeout=timeout)
 except(OSError,subprocess.SubprocessError):return None
 if r.returncode!=0:return None
 a={};c=r.stdout or b''
 for b in c.split(b'\x00'):
  if not b:continue
  d=b.find(b'\t')
  if d<=0:continue
  f=b[:d];g=b[d+1:]
  try:e=f.decode('ascii',errors='strict').split(' ');h=g.decode('utf-8',errors='surrogateescape')
  except UnicodeDecodeError:continue
  if len(e)!=3:continue
  i,j,k=e;a[h]=(i,j,k)
 return a
def _hash_blobs_streaming(repo:str,blob_oids:List[str],timeout:float=20.0,deadline_mono:Optional[float]=None,sizes_out:Optional[Dict[str,int]]=None)->Optional[Dict[str,str]]:
 b=list(dict.fromkeys(m for m in blob_oids if m))
 if not b:return{}
 a=time.perf_counter()+max(0.01,timeout)
 if deadline_mono is not None:a=min(a,deadline_mono)
 c=a-time.perf_counter()
 if c<=0.0:return None
 proc:Optional[subprocess.Popen]=None;d:Optional[threading.Timer]=None;timed_out_flag=[False]
 try:
  proc=subprocess.Popen(["git","--no-replace-objects","-C",repo,"cat-file","--batch"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=_no_replace_env(),);assert proc.stdin is not None and proc.stdout is not None
  def _kill_on_deadline()->None:
   timed_out_flag[0]=True
   if proc is not None and proc.poll()is None:
    try:proc.kill()
    except OSError:pass
  d=threading.Timer(max(0.01,a-time.perf_counter()),_kill_on_deadline);d.daemon=True;d.start();g:Dict[str,str]={}
  for i in b:
   if timed_out_flag[0]or time.perf_counter()>=a:proc.kill();return None
   proc.stdin.write((i+NL).encode("ascii"));proc.stdin.flush();f=proc.stdout.readline()
   if not f or timed_out_flag[0]:return None
   j=f.decode("ascii",errors="replace").strip().split()
   if len(j)<3 or j[1]!="blob" or not j[2].isdigit():return None
   m=j[0];n=int(j[2]);orig_sz=n;h=hashlib.sha256()
   while n>0:
    if timed_out_flag[0]or time.perf_counter()>=a:proc.kill();return None
    k=proc.stdout.read(min(1024*1024,n))
    if not k:return None
    h.update(k);n-=len(k)
   proc.stdout.read(1);g[m]=h.hexdigest()
   if sizes_out is not None:sizes_out[m]=orig_sz
  proc.stdin.close();proc.stdin=None;e=max(0.01,a-time.perf_counter());proc.wait(timeout=e);return g if(not timed_out_flag[0]and proc.returncode==0)else None
 except(OSError,subprocess.SubprocessError):return None
 finally:
  if d is not None:d.cancel()
  if proc is not None and proc.poll()is None:
   try:proc.kill();proc.wait(timeout=1.0)
   except(OSError,subprocess.SubprocessError):pass
def _rem_timeout(default_cap,deadline_mono):
 if deadline_mono is None:return default_cap
 a=deadline_mono-time.perf_counter()
 if a<=0.0:return None
 return min(default_cap,a)
MAX_MANIFEST_BLOB_BYTES=8*1024*1024;MAX_TOTAL_MANIFEST_BYTES=32*1024*1024
def _read_blobs_batched(repo:str,blob_oids:List[str],timeout:float=15.0,max_blob_bytes:int=MAX_MANIFEST_BLOB_BYTES,max_total_bytes:int=MAX_TOTAL_MANIFEST_BYTES,deadline_mono:Optional[float]=None)->Optional[Dict[str,bytes]]:
 b=list(dict.fromkeys(n for n in blob_oids if n))
 if not b:return{}
 a=time.perf_counter()+max(0.001,timeout)
 if deadline_mono is not None:a=min(a,deadline_mono)
 if time.perf_counter()>=a:return None
 proc:Optional[subprocess.Popen]=None;timed_out_flag=[False];d:Optional[threading.Timer]=None
 try:
  proc=subprocess.Popen(["git","--no-replace-objects","-C",repo,"cat-file","--batch"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=_no_replace_env(),);assert proc.stdin is not None and proc.stdout is not None
  def _kill_on_deadline()->None:
   timed_out_flag[0]=True
   if proc is not None and proc.poll()is None:
    try:proc.kill()
    except OSError:pass
  h=a-time.perf_counter()
  if h<=0.0:proc.kill();return None
  d=threading.Timer(h,_kill_on_deadline);d.daemon=True;d.start();k:Dict[str,bytes]={};c=0
  for e in b:
   if timed_out_flag[0]or time.perf_counter()>=a:proc.kill();return None
   proc.stdin.write((e+NL).encode("ascii"));proc.stdin.flush();m=proc.stdout.readline()
   if not m:return None
   f=m.decode("ascii",errors="replace").strip().split()
   if len(f)<3 or f[1]!="blob" or not f[2].isdigit():return None
   n=f[0];j=int(f[2])
   if j>max_blob_bytes or(c+j)>max_total_bytes:proc.kill();return None
   g:List[bytes]=[];o=j
   while o>0:
    if timed_out_flag[0]or time.perf_counter()>=a:proc.kill();return None
    i=proc.stdout.read(min(1024*1024,o))
    if not i:return None
    g.append(i);o-=len(i)
   proc.stdout.read(1);k[n]=b"".join(g);c+=j
  proc.stdin.close();proc.stdin=None;proc.wait(timeout=max(0.01,a-time.perf_counter()));return k if(not timed_out_flag[0]and proc.returncode==0)else None
 except(OSError,subprocess.SubprocessError):return None
 finally:
  if d is not None:d.cancel()
  if proc is not None and proc.poll()is None:
   try:proc.kill();proc.wait(timeout=1.0)
   except(OSError,subprocess.SubprocessError):pass
def _check_regular_blob_entry(entries,target_path,context_label,errors):
 a=entries.get(target_path)
 if a is None:errors.append(f"{context_label}: referenced asset '{target_path}' is missing from committed tree (gitignored/untracked or staged-only)");return None
 d,c,b=a
 if d=='120000':errors.append(f"{context_label}: referenced asset '{target_path}' is a symlink (mode 120000); regular committed blob (100644/100755) required");return None
 if d=='160000' or c=='commit':errors.append(f"{context_label}: referenced asset '{target_path}' is a gitlink/submodule (mode {d}); regular committed blob (100644/100755) required");return None
 if d not in('100644','100755')or c!='blob':errors.append(f"{context_label}: referenced asset '{target_path}' has unsupported git mode/type ({d} {c}); regular committed blob required");return None
 return b
def _sha256_file(path):
 h=hashlib.sha256()
 try:
  with open(path,'rb')as f:
   while True:
    a=f.read(1024*1024)
    if not a:break
    h.update(a)
  return h.hexdigest()
 except OSError:return None
def verify_committed_tree_manifests(repo:str,rev:str='HEAD',verify_hashes:bool=False,check_disk_hashes:bool=False,timeout:float=20.0,deadline_mono:Optional[float]=None)->Dict[str,Any]:
 ab=_rem_timeout(min(10.0,timeout),deadline_mono)
 if ab is None:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':'','manifests_checked':0,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':['deadline expired before resolving tree OID']}
 tree_oid=resolve_tree_oid(repo,rev,timeout=ab)
 if not tree_oid:return{'ok':False,'timed_out':deadline_mono is not None and time.perf_counter()>=deadline_mono,'transient_error':True,'tree_oid':'','manifests_checked':0,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':[f'cannot resolve tree OID for {rev!r} in {repo}']}
 af=_rem_timeout(timeout,deadline_mono)
 if af is None:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':0,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':['deadline expired before git ls-tree']}
 j=parse_ls_tree_rz(repo,tree_oid,timeout=af)
 if j is None:return{'ok':False,'timed_out':deadline_mono is not None and time.perf_counter()>=deadline_mono,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':0,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':[f'git ls-tree --full-tree -rz {tree_oid} failed in {repo}']}
 o=repo
 if check_disk_hashes:
  ac=_rem_timeout(min(5.0,timeout),deadline_mono)
  if ac is None:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':0,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':['deadline expired before resolving worktree toplevel']}
  o=resolve_worktree_toplevel(repo,timeout=ac)or repo
 a=[];l=0;n=0;t=0;k=0;d=[];b=[]
 for idx_t,(tree_path,(mode,obj_type,manifest_oid))in enumerate(sorted(j.items())):
  if deadline_mono is not None and(idx_t&63)==0 and time.perf_counter()>=deadline_mono:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':l,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':['deadline expired while scanning tree entries']}
  y=posixpath.basename(tree_path);v=is_manifest_filename(y)
  if v is None:continue
  l+=1
  if mode=='120000':a.append(f"manifest '{tree_path}' is a symlink (mode 120000); regular committed blob required");continue
  if mode=='160000' or obj_type=='commit':a.append(f"manifest '{tree_path}' is a gitlink/submodule (mode {mode}); regular committed blob required");continue
  if mode not in('100644','100755')or obj_type!='blob':a.append(f"manifest '{tree_path}' has unsupported mode/type ({mode} {obj_type})");continue
  d.append((tree_path,y,v,manifest_oid,posixpath.dirname(tree_path)));b.append(manifest_oid)
 f={}
 if b:
  ag=_rem_timeout(min(15.0,timeout),deadline_mono)
  if ag is None:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':l,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':['deadline expired before reading manifest blobs']}
  _y=_read_blobs_batched(repo,b,timeout=ag,deadline_mono=deadline_mono)
  if _y is None:return{'ok':False,'timed_out':deadline_mono is not None and time.perf_counter()>=deadline_mono,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':l,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':[f'git cat-file --batch failed reading manifest blobs in {repo}']}
  f=_y
 pending_hash_checks=[]
 for tree_path,y,v,manifest_oid,manifest_dir in d:
  if deadline_mono is not None and time.perf_counter()>=deadline_mono:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired while parsing manifests']}
  _u=f.get(manifest_oid)
  if _u is None:a.append(f"cannot read committed manifest '{tree_path}' ({manifest_oid[:12]})");continue
  try:z=_u.decode('utf-8')
  except UnicodeDecodeError as exc:a.append(f"manifest '{tree_path}' is not valid UTF-8: {exc}");continue
  if v=='sha256sums':
   for lineno,ad in enumerate(z.splitlines(),1):
    if deadline_mono is not None and(lineno&31)==0 and time.perf_counter()>=deadline_mono:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired while parsing SHA256SUMS']}
    line=ad.rstrip('\r')
    if not line.strip()or line.lstrip().startswith('#'):continue
    m=SHA256_LINE_RX.match(line)
    if not m:a.append(f'{tree_path}:{lineno}: malformed SHA256SUMS line: {line[:120]!r}');continue
    expected_hex=m.group(1).lower();clean_rel=normalize_manifest_relpath(m.group(2))
    if not clean_rel:a.append(f'{tree_path}:{lineno}: invalid or traversal asset path: {m.group(2)[:120]!r}');continue
    target_path=f'{manifest_dir}/{clean_rel}'if manifest_dir else clean_rel;n+=1;ctx_lbl=f'{tree_path}:{lineno}';h=_check_regular_blob_entry(j,target_path,ctx_lbl,a)
    if h:
     if verify_hashes or check_disk_hashes:pending_hash_checks.append((ctx_lbl,target_path,h,expected_hex))
     else:k+=1
  elif v=='json_manifest':
   if y=='ARCHIVE_MANIFEST.json':
    aj,aa,_v=parse_archive_manifest_strict(z,tree_path,deadline_mono=deadline_mono)
    if _v==['__WB_DEADLINE_EXPIRED__']:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired while parsing ARCHIVE_MANIFEST.json']}
    if _v:a.extend(_v);continue
    decl_b_map={normalize_manifest_relpath(it.get('path')or it.get('file')or it.get('rel_path')or ''):it.get('bytes')for it in((aj or{}).get('assets')or[])if isinstance(it,dict)and isinstance(it.get('bytes'),int)}
    for idx_a,(slot_label,clean_rel,c,expected_exec)in enumerate(aa):
     if deadline_mono is not None and(idx_a&31)==0 and time.perf_counter()>=deadline_mono:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired while checking ARCHIVE_MANIFEST.json assets']}
     target_path=f'{manifest_dir}/{clean_rel}'if manifest_dir else clean_rel;n+=1;ctx_lbl=f'{tree_path} ({slot_label})';h=_check_regular_blob_entry(j,target_path,ctx_lbl,a)
     if h:
      if expected_exec is not None:
       c_mode=j[target_path][0];_p=c_mode=='100755'
       if _p!=expected_exec:a.append(f"{ctx_lbl}: committed git mode {c_mode} for '{target_path}' does not match manifest executable={expected_exec}");continue
       if check_disk_hashes:
        p=o;w=False
        for q in target_path.split('/'):
         p=os.path.join(p,q)
         if os.path.islink(p):w=True;break
        i=os.path.join(o,*target_path.split('/'))
        if not w and os.path.isfile(i)and(bool(os.lstat(i).st_mode&73)!=expected_exec):a.append(f"{ctx_lbl}: working-tree executable bit for '{target_path}' does not match manifest executable={expected_exec}");continue
      if verify_hashes or check_disk_hashes:pending_hash_checks.append((ctx_lbl,target_path,h,c,decl_b_map.get(clean_rel)))
      else:k+=1
    continue
   try:s=json.loads(z,object_pairs_hook=_no_dup_json_pairs)
   except ValueError as exc:a.append(f'{tree_path}: invalid JSON: {exc}');continue
   if not isinstance(s,dict):a.append(f'{tree_path}: expected top-level JSON object');continue
   _l=False;g=[]
   for key_name in('files','assets'):
    if key_name in s:
     x=s[key_name]
     if not isinstance(x,list):a.append(f"{tree_path}: '{key_name}' must be a JSON array");_l=True;continue
     _l=True
     for idx,item in enumerate(x):g.append((f'{key_name}[{idx}]',item))
   if not _l:a.append(f"{tree_path}: JSON manifest must contain 'files' or 'assets' list");continue
   _h=False
   for idx_g,(slot_label,item)in enumerate(g):
    if deadline_mono is not None and(idx_g&31)==0 and time.perf_counter()>=deadline_mono:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired while parsing JSON manifest']}
    c=None;_m=False;expected_exec=None
    if isinstance(item,str):
     if _h:a.append(f'{tree_path} ({slot_label}): ARCHIVE_MANIFEST.json entry must be an object with sha256');continue
     raw_rel=item
    elif isinstance(item,dict):
     raw_rel=item.get('path')if 'path' in item else item.get('file')if 'file' in item else item.get('rel_path')
     if 'executable' in item:
      raw_ex=item['executable']
      if not isinstance(raw_ex,bool):a.append(f'{tree_path} ({slot_label}): malformed executable value {raw_ex!r} (expected JSON boolean)');continue
      expected_exec=raw_ex
     if 'sha256' in item:
      _m=True;raw_sha=item['sha256']
      if isinstance(raw_sha,str)and re.fullmatch('[0-9a-fA-F]{64}',raw_sha):c=raw_sha.lower()
      else:a.append(f'{tree_path} ({slot_label}): malformed sha256 value {raw_sha!r} (expected 64 hex chars)');continue
    else:a.append(f'{tree_path} ({slot_label}): invalid asset entry {item!r}');continue
    if _h and(not _m):a.append(f'{tree_path} ({slot_label}): ARCHIVE_MANIFEST.json asset entry missing required sha256');continue
    clean_rel=normalize_manifest_relpath(raw_rel)if isinstance(raw_rel,str)else None
    if not clean_rel:a.append(f'{tree_path} ({slot_label}): invalid or traversal asset path {raw_rel!r}');continue
    target_path=f'{manifest_dir}/{clean_rel}'if manifest_dir else clean_rel
    if not _h and manifest_dir and(target_path not in j)and clean_rel.startswith(manifest_dir+'/')and(clean_rel in j):target_path=clean_rel
    n+=1;ctx_lbl=f'{tree_path} ({slot_label})';h=_check_regular_blob_entry(j,target_path,ctx_lbl,a)
    if h:
     if expected_exec is not None:
      c_mode=j[target_path][0];_p=c_mode=='100755'
      if _p!=expected_exec:a.append(f"{ctx_lbl}: committed git mode {c_mode} for '{target_path}' does not match manifest executable={expected_exec}");continue
      if check_disk_hashes:
       p=o;w=False
       for q in target_path.split('/'):
        p=os.path.join(p,q)
        if os.path.islink(p):w=True;break
       i=os.path.join(o,*target_path.split('/'))
       if not w and os.path.isfile(i)and(bool(os.lstat(i).st_mode&73)!=expected_exec):a.append(f"{ctx_lbl}: working-tree executable bit for '{target_path}' does not match manifest executable={expected_exec}");continue
     if c and(verify_hashes or check_disk_hashes):pending_hash_checks.append((ctx_lbl,target_path,h,c))
     elif check_disk_hashes:pending_hash_checks.append((ctx_lbl,target_path,h,''))
     else:k+=1
 e={};bsz_map:Dict[str,int]={};_q=bool(pending_hash_checks and(verify_hashes or any((not it[3]for it in pending_hash_checks))))
 if _q:
  ah=_rem_timeout(timeout,deadline_mono)
  if ah is None:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired before verifying committed asset blob hashes']}
  _z=_hash_blobs_streaming(repo,[it[2]for it in pending_hash_checks if verify_hashes or not it[3]],timeout=ah,deadline_mono=deadline_mono,sizes_out=bsz_map)
  if _z is None:return{'ok':False,'timed_out':deadline_mono is not None and time.perf_counter()>=deadline_mono,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':[f'streaming git cat-file --batch failed hashing referenced asset blobs in {repo}']}
  e=_z
 for ph_item in pending_hash_checks:
  ctx_lbl,target_path,h,expected_hex=ph_item[:4];exp_b=ph_item[4]if len(ph_item)>4 else None
  if deadline_mono is not None and time.perf_counter()>=deadline_mono:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':tree_oid,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired while hashing asset files']}
  u=True
  if expected_hex and verify_hashes:
   actual_hex=e.get(h)
   if actual_hex is None:a.append(f"{ctx_lbl}: failed reading committed blob '{target_path}'");u=False
   elif actual_hex!=expected_hex:a.append(f"{ctx_lbl}: committed blob SHA-256 mismatch for '{target_path}' (expected {expected_hex[:12]}..., got {actual_hex[:12]}...)");u=False
   elif exp_b is not None and bsz_map.get(h)!=exp_b:a.append(f"{ctx_lbl}: committed blob byte count {bsz_map.get(h)} for '{target_path}' does not match manifest bytes={exp_b}");u=False
  if check_disk_hashes:
   ref_hex=expected_hex if expected_hex else e.get(h)or '';_s=o;_o=False
   for ao in target_path.split('/'):
    _s=os.path.join(_s,ao)
    if os.path.islink(_s):_o=True;break
   _w=os.path.join(o,*target_path.split('/'))
   if _o or not os.path.isfile(_w):a.append(f"{ctx_lbl}: working-tree file missing or traverses a symlink: '{target_path}'");u=False
   elif not ref_hex:a.append(f"{ctx_lbl}: failed reading committed blob SHA-256 for '{target_path}'");u=False
   else:
    disk_hex=_sha256_file(_w)
    if disk_hex!=ref_hex:a.append(f"{ctx_lbl}: working-tree SHA-256 mismatch for '{target_path}' (expected {ref_hex[:12]}..., got {(disk_hex or 'unreadable')[:12]}...)");u=False
    elif exp_b is not None and os.lstat(_w).st_size!=exp_b:a.append(f"{ctx_lbl}: working-tree byte count for '{target_path}' does not match manifest bytes={exp_b}");u=False
  if u:
   if expected_hex:t+=1
   else:k+=1
 return{'ok':len(a)==0,'timed_out':False,'transient_error':False,'tree_oid':tree_oid,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':a}
def is_vault_common_dir(common_dir:str,cfg:Optional[Dict[str,Any]]=None)->bool:
 if isinstance(cfg,dict)and isinstance(cfg.get("vault_dir"),str)and cfg["vault_dir"].strip():c=cfg["vault_dir"]
 else:c=wbconf.trusted_vault_dir()
 b=os.path.realpath(os.path.expanduser(str(c)));e=os.path.realpath(common_dir)
 if os.path.exists(os.path.join(b,".git")):
  a=resolve_worktree_toplevel(b)
  if a and os.path.realpath(a)==b:
   d=wbconf.git_common_dir(b)
   if d:return e==os.path.realpath(d)
 return False
def _is_ancestor(repo,anc_oid,desc_oid):
 if anc_oid==desc_oid:return True
 try:r=subprocess.run(['git','--no-replace-objects','-C',repo,'merge-base','--is-ancestor',anc_oid,desc_oid],capture_output=True,env=_no_replace_env(),timeout=5.0);return r.returncode==0
 except(OSError,subprocess.SubprocessError):return False
def _review_covers_outgoing_push(repo,marker,local_oid,remote_oid):
 a=str(marker.get('base_oid')or '').strip();b=str(marker.get('target_commit_oid')or '').strip()
 if not a or not b or a==b:return False
 if b!=local_oid:return False
 if ZERO_OID_RX.match(remote_oid):return bool(ZERO_OID_RX.match(a))
 return a==remote_oid
def evaluate_workbench_pre_push(repo:str,stdin_bytes:bytes,env:Optional[Dict[str,str]]=None,cfg:Optional[Dict[str,Any]]=None)->Tuple[int,List[str]]:
 i=env if env is not None else os.environ;j=cfg if cfg is not None else wbconf.load();a=[]
 for d in stdin_bytes.split(b'\n'):
  if d.endswith(b'\r'):d=d[: -1]
  if not d:continue
  w=d.split(b' ')
  if len(w)!=4 or any((not p for p in w)):return(1,['[wb-pre-push] BLOCKED push: malformed pre-push stdin record (expected 4 ASCII-space-delimited fields).'])
  l,e,k,f=w
  if len(e)not in(40,64)or len(f)!=len(e)or(not re.fullmatch(b'[0-9a-fA-F]+',e))or(not re.fullmatch(b'[0-9a-fA-F]+',f)):return(1,['[wb-pre-push] BLOCKED push: malformed commit OID in pre-push stdin record (expected matching 40- or 64-hex OIDs).'])
  q=e.decode('ascii').lower();n=f.decode('ascii').lower();o=k.decode('utf-8',errors='surrogateescape')
  if o in PROTECTED_REFS and ZERO_OID_RX.match(q):return(1,[f'[wb-pre-push] BLOCKED deletion of protected branch {o} (zero local OID).'])
  if ZERO_OID_RX.match(q):continue
  if o in PROTECTED_REFS:a.append((q,o,n))
 if not a:return(0,[])
 g=wbconf.git_common_dir(repo)
 if not g:return(1,[f'[wb-pre-push] BLOCKED protected push in {repo}: failed to resolve git_common_dir (fail-closed).'])
 c=is_vault_common_dir(g,cfg);t=float(j.get('review_ttl_minutes')or 45.0);m=str(i.get('REVIEW_SKIP')or '').strip();b=[];u=[]
 for q,o,n in a:
  s=resolve_tree_oid(repo,q)
  if not s:u.append(f'[wb-pre-push] Cannot resolve tree OID for outgoing commit {q[:12]} -> {o}.');continue
  if c:pass
  elif m:b.append(f'[wb-pre-push] REVIEW_SKIP={m!r}: bypassing code-review check for {q[:12]} -> {o} (committed asset manifest verification still enforced).')
  else:
   r=f'EMPTY..{q[:12]}'if ZERO_OID_RX.match(n)else f'{n[:12]}..{q[:12]}';v=wbconf.load_authorizing_code_review(g,s,ttl_minutes=t)
   if v is None:u.append(f"[wb-pre-push] BLOCKED push of {q[:12]} (tree {s[:12]}) -> {o}: no fresh authorizing `cross-review --kind code` marker found within {int(t)}m.\n  Run: cross-review --kind code --goal '...' --repo . --diff {r}\n  (Or prefix trivial one-line/offline pushes with REVIEW_SKIP='<reason>'.)")
   elif not _review_covers_outgoing_push(repo,v,q,n):u.append(f"[wb-pre-push] BLOCKED push of {q[:12]} -> {o}: recorded review base {str(v.get('base_oid',''))[:12]} does not cover remote tip {n[:12]}.\n  Re-run against the full outgoing range: cross-review --kind code --goal '...' --repo . --diff {r}")
  h=verify_committed_tree_manifests(repo,rev=q,verify_hashes=True,check_disk_hashes=False)
  if not h['ok']:
   u.append(f'[wb-pre-push] BLOCKED push of {q[:12]} -> {o}: committed-tree asset manifest integrity failed (NEVER bypassed by REVIEW_SKIP):')
   for x in h['errors']:u.append(f'  - {x}')
 if u:return(1,b+u)
 return(0,b)
_UNSET=object()
def _no_dup_json_pairs(pairs):
 a={}
 for k_p,b in pairs:
  if k_p in a:raise ValueError(f'duplicate JSON key {k_p!r}')
  a[k_p]=b
 return a
def parse_archive_manifest_strict(text:str,ctx_label:str="ARCHIVE_MANIFEST.json",deadline_mono:Optional[float]=None)->Tuple[Optional[Dict[str,Any]],List[Tuple[str,str,str,Optional[bool]]],List[str]]:
 errs:List[str]=[]
 try:doc=json.loads(text,object_pairs_hook=_no_dup_json_pairs)
 except ValueError as exc:return None,[],[f"{ctx_label}: invalid JSON: {exc}"]
 if not isinstance(doc,dict):return None,[],[f"{ctx_label}: expected top-level JSON object"]
 if "files" in doc and not isinstance(doc["files"],list):errs.append(f"{ctx_label}: 'files' must be a JSON array")
 assets=doc.get("assets")
 if not isinstance(assets,list)or len(assets)==0:errs.append(f"{ctx_label}: ARCHIVE_MANIFEST.json must contain a non-empty 'assets' array with sha256 digests");return None,[],errs
 if "file_count" in doc and "total_files" in doc and doc["file_count"]!=doc["total_files"]:errs.append(f"{ctx_label}: inconsistent 'file_count' ({doc['file_count']!r}) vs 'total_files' ({doc['total_files']!r})")
 for fc_key in("total_files","file_count"):
  if fc_key in doc:
   fc_v=doc[fc_key]
   if not isinstance(fc_v,int)or isinstance(fc_v,bool)or fc_v!=len(assets):errs.append(f"{ctx_label}: '{fc_key}' ({fc_v!r}) does not match assets count ({len(assets)})")
 tot_decl:Optional[int]=None
 if "total_bytes" in doc:
  tb_v=doc["total_bytes"]
  if not isinstance(tb_v,int)or isinstance(tb_v,bool)or tb_v<0:errs.append(f"{ctx_label}: invalid 'total_bytes' ({tb_v!r})")
  else:tot_decl=tb_v
 if "files" in doc and isinstance(doc["files"],list):
  norm_files=[normalize_manifest_relpath(x)if isinstance(x,str)else None for x in doc["files"]];d=[normalize_manifest_relpath(a.get("path")if isinstance(a,dict)and isinstance(a.get("path"),str)else "")for a in assets]
  if any(nf is None for nf in norm_files)or norm_files!=d:return None,[],[f"{ctx_label}: ARCHIVE_MANIFEST.json 'files' list does not match 'assets' paths"]
 parsed_items:List[Tuple[str,str,str,Optional[bool]]]=[];seen_rel:Set[str]=set();sum_b=0;all_have_b=True
 for idx,b in enumerate(assets):
  if deadline_mono is not None and(idx&31)==0 and time.perf_counter()>=deadline_mono:return None,[],['__WB_DEADLINE_EXPIRED__']
  slot=f"assets[{idx}]"
  if not isinstance(b,dict):errs.append(f"{ctx_label} ({slot}): ARCHIVE_MANIFEST.json entry must be an object with sha256");continue
  raw_rel=b.get("path")if "path" in b else(b.get("file")if "file" in b else b.get("rel_path"));expected_exec:Optional[bool]=None
  if "executable" in b:
   raw_ex=b["executable"]
   if not isinstance(raw_ex,bool):errs.append(f"{ctx_label} ({slot}): malformed executable value {raw_ex!r} (expected JSON boolean)");continue
   expected_exec=raw_ex
  if "bytes" in b:
   nb_v=b["bytes"]
   if not isinstance(nb_v,int)or isinstance(nb_v,bool)or nb_v<0:errs.append(f"{ctx_label} ({slot}): malformed bytes value {nb_v!r} (expected non-negative integer)");continue
   sum_b+=nb_v
  else:all_have_b=False
  if "sha256" not in b:errs.append(f"{ctx_label} ({slot}): ARCHIVE_MANIFEST.json asset entry missing required sha256");continue
  raw_sha=b["sha256"]
  if not(isinstance(raw_sha,str)and re.fullmatch(r"[0-9a-fA-F]{64}",raw_sha)):errs.append(f"{ctx_label} ({slot}): malformed sha256 value {raw_sha!r} (expected 64 hex chars)");continue
  c=normalize_manifest_relpath(raw_rel)if isinstance(raw_rel,str)else None
  if not c:errs.append(f"{ctx_label} ({slot}): invalid or traversal asset path {raw_rel!r}");continue
  if c in seen_rel:errs.append(f"{ctx_label} ({slot}): duplicate asset path {c!r}");continue
  seen_rel.add(c);parsed_items.append((slot,c,raw_sha.lower(),expected_exec))
 if tot_decl is not None and all_have_b and not errs and sum_b!=tot_decl:errs.append(f"{ctx_label}: 'total_bytes' ({tot_decl}) does not match sum of asset bytes ({sum_b})")
 return(doc if not errs else None),parsed_items,errs
NON_PASSTHROUGH_SPECIAL_HOOKS=("push-to-checkout","proc-receive","fsmonitor-watchman")
def _reject_control_chars_in_hook_spec(val,field_name):
 if any((ch in val for ch in('\r','\n','\x00'))):raise ValueError(f'refused CR/LF/NUL control character in {field_name}')
def _unescape_git_cfg_val(raw_v:str)->str:
 c:List[str]=[];b=False;i=0;n=len(raw_v);a=0
 while i<n:
  ch=raw_v[i]
  if not b and ch in('#',';'):break
  if ch=='"':b=not b;a=len(c);i+=1;continue
  if ch=='\\' and i+1<n:
   nx=raw_v[i+1];c.append({'n':'\n','t':'\t','b':'\b','\\':'\\','"':'"'}.get(nx,nx));a=len(c);i+=2;continue
  c.append(ch);i+=1
 d=''.join(c)
 return d[:a]+d[a:].rstrip()
def _parse_local_git_config_hooks_path(config_file):
 if not os.path.isfile(config_file):return(None,False)
 b='';d=False;c=None
 try:
  with open(config_file,encoding='utf-8',errors='replace')as f:
   for g in f:
    s=g.strip()
    if not s or s.startswith(('#',';')):continue
    if s.startswith('[')and ']' in s:
     b=s[1:s.index(']')].strip().lower()
     if b=='include' or b.startswith('includeif ')or b.startswith('includeif"'):d=True
     continue
    if '=' in s:
     k,v=s.split('=',1);e=k.strip().lower();a=_unescape_git_cfg_val(v.lstrip())
     if b=='core' and e=='hookspath':c=a
     elif b=='extensions' and e=='worktreeconfig' and(a.lower()in('true','1','yes','on')):d=True
 except OSError:return(None,True)
 return(c,d)
def _fast_common_dir_local(repo_dir:str,timeout:float)->Optional[str]:
 dg=os.path.join(repo_dir,'.git')
 try:
  st=os.lstat(dg)
  if stat.S_ISDIR(st.st_mode)and(not os.path.islink(os.path.join(dg,'HEAD')))and os.path.isfile(os.path.join(dg,'HEAD'))and os.path.isdir(os.path.join(dg,'objects')):return os.path.realpath(dg)
  if stat.S_ISREG(st.st_mode):
   ln=Path(dg).read_text(encoding='utf-8',errors='replace').splitlines()[0].strip()
   if ln.startswith('gitdir:'):
    a=ln[7:].strip();gd=a if os.path.isabs(a)else os.path.join(repo_dir,a);cf=os.path.join(gd,'commondir')
    cd=os.path.join(gd,Path(cf).read_text(encoding='utf-8',errors='replace').strip())if os.path.isfile(cf)else gd
    if os.path.isfile(os.path.join(cd,'HEAD'))and os.path.isdir(os.path.join(cd,'objects')):return os.path.realpath(cd)
 except(OSError,IndexError):pass
 return wbconf.git_common_dir(repo_dir,timeout=timeout)if timeout>0 else None
def inspect_repo_local_hooks_fast(repo:str|Path,common_dir:Optional[str]=None,timeout:float=0.25)->Dict[str,Any]:
 e=os.path.abspath(os.path.expanduser(str(repo)));h=common_dir or _fast_common_dir_local(e,timeout)
 if not h:return{'indeterminate':os.path.lexists(os.path.join(e,'.git')),'ungated_hooks_dir':'','shadowed_special_hooks':[]}
 i=os.path.realpath(h);g=Path(i)/'hooks';f,j=_parse_local_git_config_hooks_path(os.path.join(i,'config'))
 n=Path(e)/'.git'
 if n.is_file():
  try:
   A=n.read_text(encoding='utf-8',errors='replace').splitlines()[0].strip()
   if A.startswith('gitdir:'):
    u=A[7:].strip();v=Path(u)if os.path.isabs(u)else(Path(e)/u)
    if(v/'config.worktree').is_file():j=True
  except(OSError,IndexError):pass
 if j:
  if timeout<=0:return{'indeterminate':True,'ungated_hooks_dir':'','shadowed_special_hooks':[]}
  k=wbconf.scrub_git_context_env(_no_replace_env())
  try:
   r=subprocess.run(['git','-C',e,'config','--includes','--path','--get','core.hooksPath'],capture_output=True,text=True,env=k,timeout=timeout)
   if r.returncode==0:f=r.stdout.strip()or None
   elif r.returncode==1 and(not(r.stderr or '').strip()):f=None
   else:return{'indeterminate':True,'ungated_hooks_dir':'','shadowed_special_hooks':[]}
  except(OSError,subprocess.SubprocessError):return{'indeterminate':True,'ungated_hooks_dir':'','shadowed_special_hooks':[]}
 m=str(wbconf.load().get('git_hooks_mode')or 'global').strip().lower()=='repo'
 if f:
  b=Path(os.path.expanduser(f))
  if not b.is_absolute():b=Path(e)/b
  l='' if _is_active_managed_pre_push(b/'pre-push')else str(b);a=[]
  if not m and os.path.realpath(b)!=os.path.realpath(g):
   for c in NON_PASSTHROUGH_SPECIAL_HOOKS:
    d=g/c
    if d.is_file()and os.access(d,os.X_OK):a.append(c)
  return{'indeterminate':False,'ungated_hooks_dir':l,'shadowed_special_hooks':a}
 if m:
  w=Path(os.path.expanduser('~'));o=Path(os.path.expanduser(os.environ.get('XDG_CONFIG_HOME')or str(w/'.config')));p=None;q=False
  for z in(o/'git'/'config',w/'.gitconfig'):
   if z.is_file():
    gv,gi=_parse_local_git_config_hooks_path(str(z))
    if gv is not None:p=gv
    if gi:q=True
  if q:
   if timeout<=0:return{'indeterminate':True,'ungated_hooks_dir':'','shadowed_special_hooks':[]}
   x=_git_env_for_home(w)
   for z in(o/'git'/'config',w/'.gitconfig'):
    if not z.is_file():continue
    try:
     rg=subprocess.run(['git','config','--file',str(z),'--includes','--get-all','core.hooksPath'],capture_output=True,text=True,env=x,timeout=timeout);y=[ln.strip()for ln in(rg.stdout or '').splitlines()if ln.strip()]
     if rg.returncode==0 and y:p=y[-1]
    except subprocess.TimeoutExpired:return{'indeterminate':True,'ungated_hooks_dir':'','shadowed_special_hooks':[]}
    except(OSError,subprocess.SubprocessError):pass
  s=g
  if p:
   t=os.path.expanduser(p)
   s=Path(t)if os.path.isabs(t)else(Path(e)/t)
  l='' if _is_active_managed_pre_push(s/'pre-push')else str(s);return{'indeterminate':False,'ungated_hooks_dir':l,'shadowed_special_hooks':[]}
 a=[]
 for c in NON_PASSTHROUGH_SPECIAL_HOOKS:
  d=g/c
  if d.is_file()and os.access(d,os.X_OK):a.append(c)
 return{'indeterminate':False,'ungated_hooks_dir':'','shadowed_special_hooks':a}
def find_shadowed_special_local_hooks(repo:str|Path)->List[str]:return list(inspect_repo_local_hooks_fast(repo).get("shadowed_special_hooks")or[])
_HOOKS_DIR_LOCKS_GUARD=threading.Lock();_HOOKS_DIR_PROCESS_LOCKS:Dict[str,threading.RLock]={};_HOOKS_DIR_LOCAL=threading.local()
@contextlib.contextmanager
def _hold_hooks_dir_lock(hooks_dir:Path):
 d=os.path.realpath(str(hooks_dir))
 with _HOOKS_DIR_LOCKS_GUARD:
  f=_HOOKS_DIR_PROCESS_LOCKS.get(d)
  if f is None:f=threading.RLock();_HOOKS_DIR_PROCESS_LOCKS[d]=f
 a:Dict[str,int]=getattr(_HOOKS_DIR_LOCAL,"depths",None)
 if a is None:a={};_HOOKS_DIR_LOCAL.depths=a
 with f:
  g=a.get(d,0)
  if g>0:
   a[d]=g+1
   try:yield
   finally:a[d]=g
   return
  b=Path(wbconf.state_dir("git-hooks"))/"dir-locks";b.mkdir(parents=True,exist_ok=True);e=hashlib.sha256(d.encode("utf-8",errors="surrogateescape")).hexdigest()[:32];c=b/f"{e}.lock";fd=os.open(str(c),os.O_RDWR|os.O_CREAT|getattr(os,"O_NOFOLLOW",0),0o600);a[d]=1
  try:
   if fcntl is not None:fcntl.flock(fd,fcntl.LOCK_EX)
   yield
  finally:
   a.pop(d,None)
   if fcntl is not None:
    try:fcntl.flock(fd,fcntl.LOCK_UN)
    except OSError:pass
   try:os.close(fd)
   except OSError:pass
def _create_backup_noreplace(src_name,dst_name,dir_fd=None,hooks_dir=None):
 try:
  if dir_fd is not None:os.link(src_name,dst_name,src_dir_fd=dir_fd,dst_dir_fd=dir_fd,follow_symlinks=False)
  else:assert hooks_dir is not None;os.link(str(hooks_dir/src_name),str(hooks_dir/dst_name),follow_symlinks=False)
  return
 except FileExistsError:raise
 except OSError:
  import ctypes as _ctypes;import platform as _platform
  if _platform.system()=='Linux':
   b=_platform.machine();c=316 if b in('x86_64','amd64')else 276 if b in('aarch64','arm64')else 0
   if c:
    e=_ctypes.CDLL(None,use_errno=True);_ctypes.set_errno(0);a=_ctypes.c_int(dir_fd if dir_fd is not None else-100);f=src_name if dir_fd is not None else str(hooks_dir/src_name);g=dst_name if dir_fd is not None else str(hooks_dir/dst_name);h=e.syscall(_ctypes.c_long(c),a,_ctypes.c_char_p(os.fsencode(f)),a,_ctypes.c_char_p(os.fsencode(g)),_ctypes.c_uint(1))
    if h==0:return
    d=_ctypes.get_errno()or 17;raise OSError(d,os.strerror(d))
  raise
def _is_valid_chained_backup_name(name):
 if name=='pre-push.wb-chained':return True
 if name.startswith('pre-push.wb-chained.'):a=name[len('pre-push.wb-chained.'):];return bool(a.isdigit()and(not a.startswith('0'))and(int(a)>=2))
 return False
_REPO_HOOKS_RLOCK=threading.RLock();_REPO_HOOKS_LOCAL=threading.local()
def _repo_hooks_registry_path():
 return Path(wbconf.state_dir('git-hooks'))/'repo-installs.json'
@contextlib.contextmanager
def _hold_repo_hooks_lock():
 with _REPO_HOOKS_RLOCK:
  b=int(getattr(_REPO_HOOKS_LOCAL,"depth",0)or 0)
  if b>0:
   _REPO_HOOKS_LOCAL.depth=b+1
   try:yield
   finally:_REPO_HOOKS_LOCAL.depth=b
   return
  a=Path(wbconf.state_dir("git-hooks"))/".repo-installs.lock";fd=os.open(str(a),os.O_RDWR|os.O_CREAT|getattr(os,"O_NOFOLLOW",0),0o600);_REPO_HOOKS_LOCAL.depth=1
  try:
   if fcntl is not None:fcntl.flock(fd,fcntl.LOCK_EX)
   yield
  finally:
   _REPO_HOOKS_LOCAL.depth=0
   if fcntl is not None:
    try:fcntl.flock(fd,fcntl.LOCK_UN)
    except OSError:pass
   os.close(fd)
def _canonical_repo_and_git_dir(repo_or_git_dir):
 a=os.path.realpath(str(repo_or_git_dir));d=wbconf.git_common_dir(a)
 if d:b=os.path.realpath(d);c=os.path.dirname(b)if os.path.basename(b)=='.git' else b;return(c,b)
 if os.path.isfile(os.path.join(a,'HEAD'))and os.path.isdir(os.path.join(a,'objects')):c=os.path.dirname(a)if os.path.basename(a)=='.git' else a;return(c,a)
 return(a,'')
def _load_repo_hooks_registry_strict(reg_p):
 if reg_p.is_symlink():raise RuntimeError(f'refused symlinked tracked repo hook registry: {reg_p}')
 if not reg_p.exists():return[]
 try:
  c=json.loads(reg_p.read_text(encoding='utf-8'))
  if not isinstance(c,list):raise ValueError('registry root must be a JSON list')
  a=[]
  for e in c:
   if not isinstance(e,dict)or not isinstance(e.get('hooks_dir'),str)or(not e['hooks_dir']):raise ValueError('invalid registry entry')
   if not(isinstance(e.get('repo'),str)and e['repo'])and(not(isinstance(e.get('git_dir'),str)and e['git_dir'])):raise ValueError('registry entry missing repo/git_dir')
   b={'repo':str(e.get('repo')or e.get('git_dir')),'hooks_dir':str(e['hooks_dir'])}
   if isinstance(e.get('git_dir'),str)and e['git_dir']:b['git_dir']=str(e['git_dir'])
   if isinstance(e.get('worktree_git_dir'),str)and e['worktree_git_dir']:b['worktree_git_dir']=str(e['worktree_git_dir'])
   if isinstance(e.get('chained_backup'),str)and e['chained_backup']:b['chained_backup']=str(e['chained_backup'])
   a.append(b)
  return a
 except(OSError,ValueError)as exc:raise RuntimeError(f'corrupted or unreadable tracked repo hook registry {reg_p}: {exc}')from exc
def record_repo_hook_install(repo:str|Path,hooks_dir:Path,chained_backup:str='none',worktree_git_dir:str='')->None:
 e=chained_backup if chained_backup else 'none';c=os.path.realpath(worktree_git_dir)if worktree_git_dir else ''
 with _hold_repo_hooks_lock():
  f=_repo_hooks_registry_path();d=_load_repo_hooks_registry_strict(f);i,g=_canonical_repo_and_git_dir(repo);j=os.path.realpath(str(hooks_dir));l=c or g or i;k=False
  for b in d:
   m=b.get('worktree_git_dir')or b.get('git_dir')or b.get('repo')
   if m==l and b.get('hooks_dir')==j:
    h=False
    if b.get('chained_backup')!=e:b['chained_backup']=e;h=True
    if c and b.get('worktree_git_dir')!=c:b['worktree_git_dir']=c;h=True
    if h:wbconf.atomic_write_json(f,d,fsync_parent=True)
    k=True;break
  if not k:
   a={'repo':i,'hooks_dir':j,'chained_backup':e}
   if g:a['git_dir']=g
   if c:a['worktree_git_dir']=c
   d.append(a);wbconf.atomic_write_json(f,d,fsync_parent=True)
def _unrecord_repo_hook_install_unlocked(repo,hooks_dir,worktree_git_dir=''):
 a=_repo_hooks_registry_path()
 if not a.exists()and(not a.is_symlink()):return
 f=_load_repo_hooks_registry_strict(a);h,i=_canonical_repo_and_git_dir(repo);g=os.path.realpath(str(hooks_dir));c=os.path.realpath(worktree_git_dir)if worktree_git_dir else ''
 if c:b=[e for e in f if not((e.get('worktree_git_dir')or '')==c and e.get('hooks_dir')==g)]
 else:d={k for k in(h,i,os.path.realpath(str(repo)))if k};b=[e for e in f if not(not e.get('worktree_git_dir')and((e.get('git_dir')or '')in d or(e.get('repo')or '')in d)and(e.get('hooks_dir')==g))]
 wbconf.atomic_write_json(a,b,fsync_parent=True)
def _unrecord_repo_hook_install(repo,hooks_dir,_locked=False,worktree_git_dir=''):
 if _locked:_unrecord_repo_hook_install_unlocked(repo,hooks_dir,worktree_git_dir=worktree_git_dir)
 else:
  with _hold_repo_hooks_lock():_unrecord_repo_hook_install_unlocked(repo,hooks_dir,worktree_git_dir=worktree_git_dir)
def _git_config_get_strict(cmd,env):
 try:r=subprocess.run(cmd,capture_output=True,text=True,env=env,timeout=5)
 except(OSError,subprocess.SubprocessError)as exc:raise RuntimeError(f"{' '.join(cmd)} failed: {exc}")from exc
 if r.returncode==0:return r.stdout.strip()
 if r.returncode==1 and(not(r.stderr or '').strip()):return ''
 raise RuntimeError(f"{' '.join(cmd)} failed (exit {r.returncode}): {(r.stderr or r.stdout).strip()}")
def uninstall_tracked_repo_hooks(cfg:Optional[Dict[str,Any]]=None,state_entry:Optional[Dict[str,Any]]=None)->None:
 with _hold_repo_hooks_lock():
  reg_p=_repo_hooks_registry_path();reg_entries=_load_repo_hooks_registry_strict(reg_p);candidates=[]
  for e in reg_entries:
   rp_s=str(e.get('repo')or '');gd_s=str(e.get('git_dir')or '');hd_p=Path(str(e['hooks_dir']))
   if not gd_s and hd_p.name=='hooks' and(hd_p.parent/'HEAD').is_file():gd_s=str(hd_p.parent)
   candidates.append((rp_s,gd_s,hd_p,True,e))
  loaded=cfg if cfg is not None else wbconf.load();home_d=Path(os.path.expanduser('~'));code_root=Path(os.path.expanduser(str(loaded.get('code_dir')or '~/code')));vault_root=Path(os.path.expanduser(str(loaded.get('vault_dir')or '~/vault')))
  st_gh=state_entry
  if st_gh is None:
   st_p=Path(os.path.expanduser('~/.local/share/factorio-workbench/install-state.json'))
   if st_p.is_file()and(not st_p.is_symlink()):
    try:
     st_doc=json.loads(st_p.read_text(encoding='utf-8'))
     if isinstance(st_doc,dict)and isinstance(st_doc.get('git_hooks'),dict):st_gh=st_doc['git_hooks']
    except(OSError,ValueError):pass
  scan_roots=[code_root,home_d/'orca'/'workspaces',vault_root,*[Path(os.path.expanduser(str(r)))for r in(loaded.get('extra_repo_roots')or())if r]]
  for env_r in(os.environ.get('WB_EXTRA_REPO_ROOTS')or '').split(os.pathsep):
   if env_r.strip():scan_roots.append(Path(os.path.expanduser(env_r.strip())))
  disc_repos,_=wbconf.discover_git_repos(scan_roots,include_bare=True)
  extra_rps=[Path(os.path.expanduser(str(x)))for x in((st_gh or{}).get('repos')or[])if isinstance(x,str)and x]
  admin_cands:List[Tuple[str,Path]]=[]
  seen_adm:Set[str]=set()
  for r_cand in[*disc_repos,*extra_rps]:
   if not r_cand.exists():continue
   cd_s=_fast_common_dir_local(str(r_cand),1.0)or wbconf.git_common_dir(str(r_cand),timeout=2.0)
   if cd_s:
    rcd=os.path.realpath(cd_s)
    if rcd not in seen_adm:seen_adm.add(rcd);admin_cands.append((str(r_cand),Path(rcd)))
  for adm_s in((st_gh or{}).get('admin_dirs')or[]):
   if isinstance(adm_s,str)and adm_s and os.path.isdir(adm_s):
    rcd=os.path.realpath(adm_s)
    if rcd not in seen_adm:seen_adm.add(rcd);admin_cands.append((rcd,Path(rcd)))
  for rp_hint,gd_path in admin_cands:
   gd_c=str(gd_path)
   for admin_sub in('hooks','wb-hooks'):
    ch_hooks=gd_path/admin_sub
    if not ch_hooks.is_symlink()and(_is_our_managed_hook(ch_hooks/'pre-push')or(ch_hooks/'.wb-preserved-hookspath.json').is_file()):candidates.append((rp_hint,gd_c,ch_hooks,False,{}))
   wt_root=gd_path/'worktrees'
   if wt_root.is_dir()and(not wt_root.is_symlink()):
    for wt_adm in sorted(wt_root.iterdir()):
     if wt_adm.is_dir()and(not wt_adm.is_symlink()):
      wt_wbh=wt_adm/'wb-hooks'
      if not wt_wbh.is_symlink()and(_is_our_managed_hook(wt_wbh/'pre-push')or(wt_wbh/'.wb-preserved-hookspath.json').is_file()):candidates.append((rp_hint,gd_c,wt_wbh,False,{'worktree_git_dir':str(wt_adm.resolve())}))
  def _build_complete_registry_record(rp_s:str,gd_s:str,hd_p:Path,wt_gd_s:str,raw_e:Dict[str,str])->Dict[str,str]:
   rec={'repo':os.path.realpath(rp_s or gd_s or wt_gd_s),'hooks_dir':os.path.realpath(str(hd_p)),'chained_backup':str(raw_e.get('chained_backup')or 'none')}
   if gd_s:rec['git_dir']=os.path.realpath(gd_s)
   if wt_gd_s:rec['worktree_git_dir']=os.path.realpath(wt_gd_s)
   return rec
  seen=set();failures=[];failed_entries=[]
  for rp,gd,hd,from_reg,raw_entry in candidates:
   wt_gd_e=str(raw_entry.get('worktree_git_dir')or '');target=wt_gd_e if wt_gd_e and os.path.isdir(wt_gd_e)else gd if gd and os.path.isdir(gd)else rp;key=(os.path.abspath(wt_gd_e or target or rp),os.path.abspath(str(hd)))
   if key in seen:continue
   seen.add(key)
   if wt_gd_e and(not os.path.exists(wt_gd_e)):
    if gd and os.path.isdir(gd)and(Path(gd)/'HEAD').is_file():
     if hd.is_dir():
      try:
       gd_real_m=os.path.realpath(gd);wt_real_m=os.path.realpath(wt_gd_e);is_admin_m=_is_git_admin_managed_hooks_dir(gd_real_m,hd,wt_git_dir=wt_real_m);shared_other_m=False
       if not is_admin_m and reg_p.is_file()and(not reg_p.is_symlink()):
        hd_real_m=os.path.realpath(hd)
        for e_m in _load_repo_hooks_registry_strict(reg_p):
         if e_m.get('hooks_dir')!=hd_real_m:continue
         other_m_key=e_m.get('worktree_git_dir')or e_m.get('git_dir')or e_m.get('repo')or ''
         if other_m_key and other_m_key!=wt_real_m:shared_other_m=True;break
       if not shared_other_m:uninstall_pre_push_hook_at(hd,recorded_chained=raw_entry.get('chained_backup'))
       _unrecord_repo_hook_install_unlocked(rp or gd,hd,worktree_git_dir=wt_gd_e)
      except(OSError,RuntimeError)as exc:failures.append(f'{wt_gd_e}: {exc}');failed_entries.append(_build_complete_registry_record(rp,gd,hd,wt_gd_e,raw_entry))
     continue
    if from_reg:failures.append(f'{wt_gd_e}: tracked worktree repository unavailable ({gd})');failed_entries.append(_build_complete_registry_record(rp,gd,hd,wt_gd_e,raw_entry))
    continue
   if not target or not os.path.isdir(target)or(not hd.is_dir()):
    if from_reg:failures.append(f'{wt_gd_e or rp or gd}: tracked repository or hooks directory unavailable ({hd})');failed_entries.append(_build_complete_registry_record(rp,gd,hd,wt_gd_e,raw_entry))
    continue
   try:rec_cb_e=raw_entry.get('chained_backup')if from_reg else None;uninstall_repo_pre_push_hook(target,hd,dry=False,_registry_locked=True,recorded_chained=rec_cb_e,worktree_git_dir=wt_gd_e)
   except RuntimeError as exc:failures.append(f'{target}: {exc}');failed_entries.append(_build_complete_registry_record(rp or target,gd,hd,wt_gd_e,raw_entry))
  if failed_entries:wbconf.atomic_write_json(reg_p,failed_entries,fsync_parent=True)
  elif reg_p.is_file():reg_p.unlink(missing_ok=True)
  if failures:raise RuntimeError('failed restoring repository Git hooks: '+'; '.join(failures))
def _external_dir_passthrough_script(ext_hooks_spec,hook_name):
 _reject_control_chars_in_hook_spec(ext_hooks_spec,'external hooks directory');_reject_control_chars_in_hook_spec(hook_name,'hook name');d=os.path.expanduser(ext_hooks_spec)
 if os.path.isabs(d):b=f'ext_hook={shlex.quote(os.path.join(d,hook_name))}'
 else:c=shlex.quote(os.path.join(ext_hooks_spec,hook_name));b=NL.join(['top=$(git rev-parse --show-toplevel 2>/dev/null || pwd)',f'ext_hook="$top"/{c}'])
 a=NL.join(['#!/bin/sh',PASSTHROUGH_MARKER,b,'if [ -f "$ext_hook" ] && [ -x "$ext_hook" ] && [ "$ext_hook" != "$0" ]; then','  exec "$ext_hook" "$@"','fi','exit 0',''])
 if len(a.encode('utf-8',errors='surrogateescape'))>4096:raise ValueError('generated external hooks passthrough script exceeds 4096-byte budget')
 return a
def _resolve_repo_worktree_gitdir(rp,clean_env):
 try:
  a=subprocess.run(['git','-C',rp,'rev-parse','--git-dir'],capture_output=True,text=True,env=clean_env,timeout=5)
  if a.returncode==0 and a.stdout.strip():b=a.stdout.strip();return os.path.realpath(b if os.path.isabs(b)else os.path.join(rp,b))
 except(OSError,subprocess.SubprocessError):pass
 return ''
def _read_entry_at_dirfd(dir_fd,name):
 try:c=os.stat(name,dir_fd=dir_fd,follow_symlinks=False)
 except FileNotFoundError:return('absent',None)
 if stat.S_ISLNK(c.st_mode):return('symlink',os.readlink(name,dir_fd=dir_fd))
 if stat.S_ISDIR(c.st_mode):return('dir',None)
 if stat.S_ISREG(c.st_mode):
  a=os.open(name,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0),dir_fd=dir_fd)
  try:
   b=os.fstat(a)
   if not stat.S_ISREG(b.st_mode):raise OSError(f'non-regular entry {name!r}')
   with os.fdopen(a,'rb')as d:return('file',(d.read(),b.st_mode&4095))
  except BaseException:
   try:os.close(a)
   except OSError:pass
   raise
 return('other',None)
def _atomic_write_at_dirfd(dir_fd:int,name:str,data:bytes,mode:int,check_sim_fail:bool=False,)->None:
 b=f".{name}.{os.getpid()}.{time.monotonic_ns()}.tmp";d=os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0);a=os.open(b,d,0o600,dir_fd=dir_fd);c=False
 try:
  try:os.fchmod(a,0o600);wbconf.write_all_bytes(a,data);os.fsync(a);os.fchmod(a,mode)
  finally:os.close(a)
  if check_sim_fail and os.environ.get("WB_SIMULATE_HOOK_WRITE_FAIL")=="1":raise OSError("Simulated pre-push wrapper staging failure")
  os.replace(b,name,src_dir_fd=dir_fd,dst_dir_fd=dir_fd);c=True
 finally:
  if not c:
   try:os.unlink(b,dir_fd=dir_fd)
   except OSError:pass
def _is_valid_managed_hook_text(text):
 h=text.replace('\r\n','\n')
 if len(h.encode('utf-8',errors='surrogateescape'))>4096 or not h.endswith('\n'):return False
 b=h.split('\n')
 if len(b)<4 or b[0]!='#!/bin/sh' or b[-1]!='':return False
 if b[1]==HOOK_MARKER:
  if len(b)not in(4,5,6,7,8,9):return False
  u=b[-2]
  try:i=shlex.split(u)
  except ValueError:return False
  if len(i)not in(4,7)or i[0]!='exec':return False
  z=i[1]
  if any((c in z for c in('\r','\n','\x00'))):return False
  if not os.path.isabs(z)or os.path.basename(z)!='wb-git-pre-push':return False
  if len(i)==4:
   if i[2:]!=['run','$@']:return False
   v=NL.join(['#!/bin/sh',HOOK_MARKER,f'exec {shlex.quote(z)} run "$@"','']);return h==v
  if i[2:]!=['run','--invoked-hook','$0','--','$@']:return False
  a=None;g=None;d=None;e='';m=''
  for f in b[2:-2]:
   if f.startswith('# wb-chained-backup: ')and a is None:
    n=f[len('# wb-chained-backup: '):]
    if n!='none' and(not _is_valid_chained_backup_name(n)):return False
    a=n
   elif f.startswith('# wb-chained-exec: ')and g is None:
    o=f[len('# wb-chained-exec: '):]
    if o not in('0','1')or a in(None,'none'):return False
    g=o=='1'
   elif f.startswith('# wb-chained-kind: ')and d is None:
    p=f[len('# wb-chained-kind: '):]
    if p not in('file','symlink')or a in(None,'none'):return False
    d=p
   elif f.startswith('# wb-chained-target-hex: ')and(not e):
    j=f[len('# wb-chained-target-hex: '):]
    if d!='symlink' or not j or len(j)%2!=0 or(not re.fullmatch('[0-9a-f]+',j)):return False
    try:e=bytes.fromhex(j).decode('utf-8',errors='surrogateescape')
    except ValueError:return False
   elif f.startswith('# wb-chained-external-dir: ')and(not m):
    y=f[len('# wb-chained-external-dir: '):]
    if not y or any((c in y for c in('\r','\n','\x00'))):return False
    m=y
   else:return False
  if a is None or(d=='symlink' and(not e)):return False
  try:w=_wrapper_script(z,'' if a=='none' else a,external_hooks_dir=m,chained_exec=g,chained_kind=d,chained_target=e)
  except ValueError:return False
  return h==w
 if b[1]==PASSTHROUGH_MARKER:
  for x in PASSTHROUGH_CLIENT_HOOKS:
   if h==_passthrough_script(x):return True
  if b[2].startswith('ext_hook='):
   try:k=shlex.split(b[2][len('ext_hook='):])
   except ValueError:return False
   if len(k)==1 and k[0]:
    q=os.path.basename(k[0]);r=os.path.dirname(k[0])
    if q in PASSTHROUGH_CLIENT_HOOKS and r:return h==_external_dir_passthrough_script(r,q)
  elif len(b)>=7 and b[2]=='top=$(git rev-parse --show-toplevel 2>/dev/null || pwd)' and b[3].startswith('ext_hook="$top"/'):
   try:l=shlex.split(b[3][len('ext_hook="$top"/'):])
   except ValueError:return False
   if len(l)==1 and l[0]:
    s=os.path.basename(l[0]);t=os.path.dirname(l[0])
    if s in PASSTHROUGH_CLIENT_HOOKS and t:return h==_external_dir_passthrough_script(t,s)
  return False
 return False
def _is_modified_managed_hook_bytes(raw_b):
 b=raw_b[:256].decode('utf-8',errors='replace').replace('\r\n','\n');a=b.split('\n')
 if len(a)<2 or a[0]!='#!/bin/sh' or a[1]not in(HOOK_MARKER,PASSTHROUGH_MARKER):return False
 if len(raw_b)>4096:return True
 try:c=raw_b.decode('utf-8')
 except UnicodeDecodeError:return True
 return not _is_valid_managed_hook_text(c)
def _is_modified_managed_hook(path):
 if not path.is_file()or path.is_symlink():return False
 try:
  a=path.lstat()
  if not stat.S_ISREG(a.st_mode):return False
  with open(path,'rb')as f:b=f.read(4097)
  return _is_modified_managed_hook_bytes(b)
 except OSError:return False
def _is_git_admin_managed_hooks_dir(common_real,hooks_dir,wt_git_dir=''):
 if not common_real or hooks_dir.is_symlink()or hooks_dir.parent.is_symlink():return False
 a=os.path.realpath(hooks_dir)
 if a in(os.path.join(common_real,'hooks'),os.path.join(common_real,'wb-hooks')):return True
 if wt_git_dir:
  b=os.path.realpath(wt_git_dir)
  if a==os.path.join(b,'wb-hooks'):return True
 c=os.path.join(common_real,'worktrees');d=os.path.dirname(a)
 if os.path.basename(a)=='wb-hooks' and os.path.dirname(d)==c:return True
 return False
def _is_hooks_dir_registered_for_repo(common_real,rp_real,hooks_dir,wt_git_dir='',_locked=False):
 a=_repo_hooks_registry_path()
 if not a.exists()and(not a.is_symlink()):return False
 if _locked:b=_load_repo_hooks_registry_strict(a)
 else:
  with _hold_repo_hooks_lock():b=_load_repo_hooks_registry_strict(a)
 c=os.path.realpath(hooks_dir);g=os.path.realpath(wt_git_dir)if wt_git_dir else '';d={k for k in(common_real,rp_real,g)if k}
 for e in b:
  if e.get('hooks_dir')!=c:continue
  f={e.get('git_dir')or '',e.get('repo')or '',e.get('worktree_git_dir')or ''}
  if f&d:return True
 return False
def _load_verified_admin_preserved_meta(repo,hooks_dir,wt_git_dir='',_registry_locked=False,require_owned=True):
 d,b=_canonical_repo_and_git_dir(repo)
 if not b or not _is_git_admin_managed_hooks_dir(b,hooks_dir,wt_git_dir=wt_git_dir):return None
 meta_file=hooks_dir/'.wb-preserved-hookspath.json'
 if not meta_file.is_file()or meta_file.is_symlink():return None
 if require_owned:
  e=_is_our_managed_hook(hooks_dir/'pre-push');f=_is_hooks_dir_registered_for_repo(b,d,hooks_dir,wt_git_dir=wt_git_dir,_locked=_registry_locked)
  if not e and(not f):return None
 try:a=json.loads(meta_file.read_text(encoding='utf-8'))
 except(OSError,ValueError)as exc:raise RuntimeError(f'cannot read {meta_file}: {exc}')from exc
 if not isinstance(a,dict):return None
 c=str(a.get('installed_hooks_path')or '')
 if not c or os.path.realpath(c)!=os.path.realpath(hooks_dir):return None
 return a
def install_repo_pre_push_hook(repo:str|Path,pre_push_bin:str,dry:bool=False,ignore_global_dir:Optional[Path]=None,force_admin_dispatcher:bool=False)->Dict[str,Any]:
 a=contextlib.nullcontext()if dry else _hold_repo_hooks_lock()
 with a:return _install_repo_pre_push_hook_locked(repo,pre_push_bin,dry=dry,ignore_global_dir=ignore_global_dir,force_admin_dispatcher=force_admin_dispatcher)
def _list_all_worktree_roots(rp,clean_env,fallback_top=''):
 a=[]
 if fallback_top:a.append(os.path.realpath(fallback_top))
 try:
  c=subprocess.run(['git','-C',rp,'worktree','list','--porcelain','-z'],capture_output=True,text=False,env=clean_env,timeout=5)
  if c.returncode!=0:return(a,False)
  if c.stdout:
   for b in c.stdout.split(b'\x00'):
    if b.startswith(b'worktree '):
     d=b[len(b'worktree '):].decode('utf-8',errors='surrogateescape')
     if d:
      e=os.path.realpath(d)
      if e not in a:a.append(e)
  return(a,True)
 except(OSError,subprocess.SubprocessError):return(a,False)
def _install_repo_pre_push_hook_locked(repo:str|Path,pre_push_bin:str,dry:bool=False,ignore_global_dir:Optional[Path]=None,force_admin_dispatcher:bool=False)->Dict[str,Any]:
 if any(c in pre_push_bin for c in("\r","\n","\x00")):raise RuntimeError("refused pre-push binary path containing CR/LF/NUL control characters")
 rp=os.path.abspath(os.path.expanduser(str(repo)));common=wbconf.git_common_dir(rp)
 if not common:raise RuntimeError(f"not a Git repository: {repo}")
 clean_env=wbconf.scrub_git_context_env(_no_replace_env());raw_cfg_hp=""
 try:
  r_raw_hp=subprocess.run(["git","-C",rp,"config","-z","--includes","--get-all","core.hooksPath"],capture_output=True,text=False,env=clean_env,timeout=5,)
  if r_raw_hp.returncode not in(0,1):raise RuntimeError(f"git config core.hooksPath lookup failed in {rp}: " f"{(r_raw_hp.stderr or b'').decode('utf-8',errors='replace').strip()}")
  if r_raw_hp.returncode==0 and r_raw_hp.stdout:
   hp_vals=[b.decode("utf-8",errors="surrogateescape")for b in r_raw_hp.stdout.split(b"\x00")if b]
   for hv in hp_vals:
    if any(c in hv for c in("\r","\n","\x00")):raise RuntimeError(f"refused core.hooksPath containing CR/LF/NUL control characters in {rp}")
   if hp_vals:raw_cfg_hp=hp_vals[-1]
 except RuntimeError:raise
 except(OSError,subprocess.SubprocessError)as exc:raise RuntimeError(f"git config core.hooksPath lookup failed in {rp}: {exc}")from exc
 hooks_dir=resolve_effective_hooks_dir(rp,ignore_dir=ignore_global_dir)
 if hooks_dir is None:raise RuntimeError(f"not a Git repository: {repo}")
 real_hd=os.path.realpath(hooks_dir);real_cd=os.path.realpath(common);toplevel=resolve_worktree_toplevel(rp);real_top=os.path.realpath(toplevel)if toplevel else "";cfg_scope="--local"
 try:
  r_sc=subprocess.run(["git","-C",rp,"config","-z","--includes","--show-scope","--get-all","core.hooksPath"],capture_output=True,text=False,env=clean_env,timeout=5,)
  if r_sc.returncode==0 and r_sc.stdout:
   sc_toks=[b.decode("utf-8",errors="surrogateescape")for b in r_sc.stdout.split(b"\x00")if b]
   for idx_s in range(len(sc_toks)-2,-1,-2):
    val_s=os.path.expanduser(sc_toks[idx_s+1])
    if ignore_global_dir is not None and os.path.isabs(val_s)and os.path.realpath(val_s)==os.path.realpath(ignore_global_dir):continue
    if sc_toks[idx_s].strip().lower()=="worktree":cfg_scope="--worktree"
    break
 except(OSError,subprocess.SubprocessError):pass
 wt_git_dir=_resolve_repo_worktree_gitdir(rp,clean_env)if cfg_scope=="--worktree" else "";admin_dir=Path(wt_git_dir)if wt_git_dir else Path(real_cd);expected_ext_hooks_dir=admin_dir/"wb-hooks"
 if admin_dir.is_symlink()or expected_ext_hooks_dir.is_symlink():raise RuntimeError(f"refused symlinked Git hooks dispatcher path: {expected_ext_hooks_dir}")
 if os.path.lexists(expected_ext_hooks_dir)and not expected_ext_hooks_dir.is_dir():raise RuntimeError(f"refused non-directory Git hooks dispatcher path: {expected_ext_hooks_dir}")
 all_wt_roots,wt_enum_ok=_list_all_worktree_roots(rp,clean_env,fallback_top=real_top);in_git_admin=(real_hd==real_cd or real_hd.startswith(real_cd+os.sep)or bool(wt_git_dir and(real_hd==os.path.realpath(wt_git_dir)or real_hd.startswith(os.path.realpath(wt_git_dir)+os.sep))))
 if not in_git_admin and not wt_enum_ok:raise RuntimeError(f"cannot enumerate linked Git worktrees in {rp} to classify core.hooksPath ({hooks_dir}); refusing non-admin hook modification")
 in_worktree=bool(not in_git_admin and any(real_hd==wtr or real_hd.startswith(wtr+os.sep)for wtr in all_wt_roots));existing_ext_src=""
 if not in_worktree and real_hd==os.path.realpath(expected_ext_hooks_dir)and not hooks_dir.is_symlink():
  mdoc=_load_verified_admin_preserved_meta(rp,hooks_dir,wt_git_dir=wt_git_dir)
  if(isinstance(mdoc,dict)and isinstance(mdoc.get("external_source_hooks_dir"),str)and mdoc["external_source_hooks_dir"]and mdoc.get("config_scope")in(None,cfg_scope)):existing_ext_src=mdoc["external_source_hooks_dir"]
 inherited_global=bool(not existing_ext_src and is_inherited_global_hooks_dir(rp,hooks_dir))
 native_managed=bool(real_hd==os.path.realpath(Path(real_cd)/"hooks")and _is_our_managed_hook(hooks_dir/"pre-push"))
 force_ext=bool(force_admin_dispatcher and not existing_ext_src and not native_managed and real_hd!=os.path.realpath(expected_ext_hooks_dir))
 use_native_ext=bool(inherited_global or force_ext or(real_hd==os.path.realpath(Path(real_cd)/"hooks")and(not _is_our_managed_hook(hooks_dir/"pre-push"))and(not any((hooks_dir/sp_h).is_file()and os.access(hooks_dir/sp_h,os.X_OK)for sp_h in NON_PASSTHROUGH_SPECIAL_HOOKS))))
 if not in_worktree and not existing_ext_src and not use_native_ext:
  was_managed=_is_our_managed_hook(hooks_dir/"pre-push");info=install_pre_push_hook_at(hooks_dir,pre_push_bin,dry=dry)
  if not dry and not inherited_global:
   rec_cb=Path(info["chained"]).name if info.get("chained")else "none"
   try:record_repo_hook_install(rp,hooks_dir,chained_backup=rec_cb,worktree_git_dir=wt_git_dir)
   except(OSError,RuntimeError):
    if not was_managed:uninstall_pre_push_hook_at(hooks_dir,recorded_chained=rec_cb)
    raise
  return info
 ext_hooks_dir=hooks_dir if existing_ext_src else(admin_dir/"wb-hooks")
 if existing_ext_src:ext_src_spec=existing_ext_src
 elif inherited_global and os.path.realpath(hooks_dir)==os.path.realpath(managed_git_hooks_dir()):ext_src_spec=str(Path(real_cd)/"hooks")
 elif not inherited_global and raw_cfg_hp and not os.path.isabs(os.path.expanduser(raw_cfg_hp)):ext_src_spec=raw_cfg_hp
 else:ext_src_spec=str(hooks_dir)
 if any(c in ext_src_spec for c in("\r","\n","\x00"))or any(c in pre_push_bin for c in("\r","\n","\x00")):raise RuntimeError(f"refused hook specification containing CR/LF/NUL control characters in {rp}")
 exp_src_spec=os.path.expanduser(ext_src_spec);ext_src_dir=Path(exp_src_spec)if os.path.isabs(exp_src_spec)else((Path(real_top)/exp_src_spec)if real_top else hooks_dir)
 if ext_src_dir.is_dir():
  for sp_h in NON_PASSTHROUGH_SPECIAL_HOOKS:
   sp_p=ext_src_dir/sp_h
   if sp_p.is_file()and os.access(sp_p,os.X_OK):raise RuntimeError(f"refusing external dispatcher for worktree hooks directory {ext_src_dir} containing executable special hook " f"{sp_h!r} (presence/absence alters native Git special-hook semantics)")
 meta_file=ext_hooks_dir/".wb-preserved-hookspath.json";ext_src_pp=ext_src_dir/"pre-push";chained_disp=str(ext_src_pp)if(ext_src_pp.is_file()and not _is_our_managed_hook(ext_src_pp))else ""
 if dry:return{"hook":str(ext_hooks_dir/"pre-push"),"chained":chained_disp,"preserved":False}
 if ext_hooks_dir.is_symlink()or(os.path.lexists(ext_hooks_dir)and not ext_hooks_dir.is_dir()):raise RuntimeError(f"refused symlinked or non-directory Git hooks dispatcher path: {ext_hooks_dir}")
 ext_lock_ctx=_hold_hooks_dir_lock(ext_hooks_dir);ext_lock_ctx.__enter__()
 try:
  if ext_hooks_dir.is_symlink()or(os.path.lexists(ext_hooks_dir)and not ext_hooks_dir.is_dir()):raise RuntimeError(f"refused symlinked or non-directory Git hooks dispatcher path: {ext_hooks_dir}")
  pre_call_hp=_git_config_get_strict(["git","-C",rp,"config",cfg_scope,"--get","core.hooksPath"],clean_env,)or None;historical_prev_hp:Optional[str]=pre_call_hp;historical_scope=cfg_scope;historical_wt_gd=wt_git_dir;prev_doc=_load_verified_admin_preserved_meta(rp,ext_hooks_dir,wt_git_dir=wt_git_dir)
  if isinstance(prev_doc,dict):
   if "previous_local_hooks_path" in prev_doc:historical_prev_hp=prev_doc["previous_local_hooks_path"]
   if isinstance(prev_doc.get("config_scope"),str)and prev_doc["config_scope"]in("--local","--worktree"):historical_scope=prev_doc["config_scope"]
   if isinstance(prev_doc.get("worktree_git_dir"),str)and prev_doc["worktree_git_dir"]:historical_wt_gd=prev_doc["worktree_git_dir"]
  created_ext_dir=not os.path.lexists(ext_hooks_dir)
  if created_ext_dir:
   try:os.mkdir(ext_hooks_dir,0o755)
   except FileExistsError:created_ext_dir=False
  ext_dir_flags=os.O_RDONLY|getattr(os,"O_DIRECTORY",0)|getattr(os,"O_NOFOLLOW",0)
  try:ext_dir_fd=os.open(str(ext_hooks_dir),ext_dir_flags)
  except OSError as exc:raise RuntimeError(f"refused opening Git hooks dispatcher directory {ext_hooks_dir}: {exc}")from exc
 except BaseException:ext_lock_ctx.__exit__(*sys.exc_info());raise
 try:
  if not os.path.samestat(os.fstat(ext_dir_fd),os.lstat(ext_hooks_dir)):raise RuntimeError(f"concurrent replacement detected on Git hooks dispatcher directory: {ext_hooks_dir}")
  pre_ext_entries:Dict[str,Tuple[str,Any]]={}
  try:
   for e_name in sorted(os.listdir(ext_dir_fd)):
    ekind,epayload=_read_entry_at_dirfd(ext_dir_fd,e_name)
    if ekind!="absent":pre_ext_entries[e_name]=(ekind,epayload)
  except OSError as exc:
   if created_ext_dir and os.path.samestat(os.fstat(ext_dir_fd),os.lstat(ext_hooks_dir)):
    try:ext_hooks_dir.rmdir()
    except OSError:pass
   raise RuntimeError(f"cannot snapshot existing dispatcher directory {ext_hooks_dir}: {exc}")from exc
  mutated_ext_names:Set[str]=set();displaced_ext_backup:List[str]=[""]
  def _rollback_ext_dir_mutations()->List[str]:
   rb_errors:List[str]=[];pending=set(mutated_ext_names);pre_push_restored=("pre-push" not in pending);bak_slot=displaced_ext_backup[0]
   if bak_slot and bak_slot in pending and bak_slot not in pre_ext_entries:
    try:
     if _read_entry_at_dirfd(ext_dir_fd,"pre-push")==pre_ext_entries.get("pre-push"):pre_push_restored=True;pending.discard("pre-push")
     else:
      bk_kind,_=_read_entry_at_dirfd(ext_dir_fd,bak_slot)
      if bk_kind!="absent":
       os.replace(bak_slot,"pre-push",src_dir_fd=ext_dir_fd,dst_dir_fd=ext_dir_fd)
       if _read_entry_at_dirfd(ext_dir_fd,"pre-push")==pre_ext_entries.get("pre-push"):
        pre_push_restored=True;pending.discard("pre-push")
        if _read_entry_at_dirfd(ext_dir_fd,bak_slot)[0]=="absent":pending.discard(bak_slot)
    except OSError:pass
   for nm in sorted(n for n in pending if ".wb-chained" not in n):
    prev_entry=pre_ext_entries.get(nm);expected_state=prev_entry if prev_entry is not None else("absent",None)
    try:
     cur_k,_=_read_entry_at_dirfd(ext_dir_fd,nm)
     if prev_entry is None:
      if cur_k in("file","symlink"):os.unlink(nm,dir_fd=ext_dir_fd)
     elif prev_entry[0]=="symlink":
      if cur_k in("file","symlink"):os.unlink(nm,dir_fd=ext_dir_fd)
      os.symlink(prev_entry[1],nm,dir_fd=ext_dir_fd)
     elif prev_entry[0]=="file":_atomic_write_at_dirfd(ext_dir_fd,nm,prev_entry[1][0],prev_entry[1][1])
     actual_after=_read_entry_at_dirfd(ext_dir_fd,nm)
     if actual_after!=expected_state:raise OSError(f"restored state verification mismatch for {nm!r}")
     if nm=="pre-push":pre_push_restored=True
    except OSError as r_exc:rec_hint=f" (recovery backup retained at {ext_hooks_dir/bak_slot})" if(nm=="pre-push" and bak_slot)else "";rb_errors.append(f"failed restoring {ext_hooks_dir/nm}: {r_exc}{rec_hint}")
   for nm in sorted(n for n in pending if ".wb-chained" in n):
    prev_entry=pre_ext_entries.get(nm)
    if prev_entry is None and nm==bak_slot and not pre_push_restored:continue
    try:
     cur_k,_=_read_entry_at_dirfd(ext_dir_fd,nm)
     if prev_entry is None:
      if cur_k in("file","symlink"):os.unlink(nm,dir_fd=ext_dir_fd)
     elif prev_entry[0]=="symlink":
      if cur_k in("file","symlink"):os.unlink(nm,dir_fd=ext_dir_fd)
      os.symlink(prev_entry[1],nm,dir_fd=ext_dir_fd)
     elif prev_entry[0]=="file":_atomic_write_at_dirfd(ext_dir_fd,nm,prev_entry[1][0],prev_entry[1][1])
    except OSError as b_exc:rb_errors.append(f"failed restoring backup slot {ext_hooks_dir/nm}: {b_exc}")
   try:os.fsync(ext_dir_fd)
   except OSError:pass
   if not rb_errors:
    try:
     if(created_ext_dir and os.path.lexists(ext_hooks_dir)and os.path.samestat(os.fstat(ext_dir_fd),os.lstat(ext_hooks_dir))):ext_hooks_dir.rmdir()
    except OSError:pass
   return rb_errors
  info:Dict[str,Any]={"hook":str(ext_hooks_dir/"pre-push"),"chained":chained_disp,"preserved":False}
  try:
   selected_ext_chained="";ext_pp_prev=pre_ext_entries.get("pre-push")
   if ext_pp_prev is not None and ext_pp_prev[0]=="file" and _is_modified_managed_hook_bytes(ext_pp_prev[1][0]):raise RuntimeError(f"modified workbench hook wrapper conflict at {ext_hooks_dir/'pre-push'}; preserving customized hook untouched")
   ext_baks:List[Tuple[int,str]]=[]
   for bnm in pre_ext_entries:
    if bnm=="pre-push.wb-chained":ext_baks.append((1,bnm))
    elif bnm.startswith("pre-push.wb-chained."):
     bsuf=bnm[len("pre-push.wb-chained."):]
     if bsuf.isdigit()and int(bsuf)>=2:ext_baks.append((int(bsuf),bnm))
   ext_baks.sort(key=lambda pair:pair[0]);is_prev_managed=bool(ext_pp_prev is not None and ext_pp_prev[0]=="file" and len(ext_pp_prev[1][0])<=4096 and _is_valid_managed_hook_text(ext_pp_prev[1][0].decode("utf-8",errors="replace")));dest_ext_bak="";selected_ext_exec:Optional[bool]=None;selected_ext_kind:Optional[str]=None;selected_ext_target:str=""
   if is_prev_managed and ext_pp_prev is not None:
    prev_txt=ext_pp_prev[1][0].decode("utf-8",errors="replace")
    for pln in prev_txt.splitlines():
     if pln.startswith("# wb-chained-backup:"):
      pval=pln.split(":",1)[1].strip()
      if pval and pval!="none":
       if pval not in pre_ext_entries:raise RuntimeError(f"recorded chained pre-push backup is missing ({ext_hooks_dir/pval}); refusing reinstall")
       selected_ext_chained=pval
     elif pln.startswith("# wb-chained-exec:"):
      eval_s=pln.split(":",1)[1].strip()
      if eval_s in("0","1"):selected_ext_exec=(eval_s=="1")
     elif pln.startswith("# wb-chained-kind:"):
      kval_s=pln.split(":",1)[1].strip()
      if kval_s in("file","symlink"):selected_ext_kind=kval_s
     elif pln.startswith("# wb-chained-target-hex:"):
      tval_s=pln.split(":",1)[1].strip()
      if tval_s:selected_ext_target=bytes.fromhex(tval_s).decode("utf-8",errors="surrogateescape")
    if selected_ext_chained:
     bk_ent=pre_ext_entries.get(selected_ext_chained)
     if bk_ent is not None:
      if selected_ext_exec is None and bk_ent[0]=="file":selected_ext_exec=bool((bk_ent[1][1]&0o111)!=0)
      if selected_ext_kind is None and bk_ent[0]in("file","symlink"):
       selected_ext_kind=bk_ent[0]
       if bk_ent[0]=="symlink":selected_ext_target=str(bk_ent[1]or "")
   elif ext_pp_prev is not None:
    if not ext_baks and "pre-push.wb-chained" not in pre_ext_entries:dest_ext_bak="pre-push.wb-chained"
    else:
     nxt_idx=max({1}|{idx for idx,_n in ext_baks})+1
     while f"pre-push.wb-chained.{nxt_idx}" in pre_ext_entries:nxt_idx+=1
     dest_ext_bak=f"pre-push.wb-chained.{nxt_idx}"
    selected_ext_chained=dest_ext_bak
    if ext_pp_prev[0]=="file":selected_ext_exec=bool((ext_pp_prev[1][1]&0o111)!=0);selected_ext_kind="file"
    elif ext_pp_prev[0]=="symlink":selected_ext_exec=bool(os.access(ext_hooks_dir/"pre-push",os.X_OK));selected_ext_kind="symlink";selected_ext_target=str(ext_pp_prev[1]or "")
    else:selected_ext_exec=bool(os.access(ext_hooks_dir/"pre-push",os.X_OK))
   pp_txt=_wrapper_script(pre_push_bin,selected_ext_chained,external_hooks_dir=ext_src_spec,chained_exec=selected_ext_exec if selected_ext_chained else None,chained_kind=selected_ext_kind if selected_ext_chained else None,chained_target=selected_ext_target if(selected_ext_chained and selected_ext_kind=="symlink")else "",)
   if not _is_valid_managed_hook_text(pp_txt):raise RuntimeError("generated pre-push wrapper failed template validation")
   pp_payload=pp_txt.encode("utf-8")
   if dest_ext_bak:
    tmp_pp=f".pre-push.{os.getpid()}.{time.monotonic_ns()}.tmp";pfd0=os.open(tmp_pp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0),0o600,dir_fd=ext_dir_fd);pub_pp=False
    try:
     try:os.fchmod(pfd0,0o600);wbconf.write_all_bytes(pfd0,pp_payload);os.fsync(pfd0);os.fchmod(pfd0,0o755)
     finally:os.close(pfd0)
     if os.environ.get("WB_SIMULATE_HOOK_WRITE_FAIL")=="1":raise OSError("Simulated pre-push wrapper staging failure")
     _create_backup_noreplace("pre-push",dest_ext_bak,dir_fd=ext_dir_fd);displaced_ext_backup[0]=dest_ext_bak;mutated_ext_names.add(dest_ext_bak);mutated_ext_names.add("pre-push");os.replace(tmp_pp,"pre-push",src_dir_fd=ext_dir_fd,dst_dir_fd=ext_dir_fd);pub_pp=True
    finally:
     if not pub_pp:
      try:os.unlink(tmp_pp,dir_fd=ext_dir_fd)
      except OSError:pass
   else:_atomic_write_at_dirfd(ext_dir_fd,"pre-push",pp_payload,0o755,check_sim_fail=True);mutated_ext_names.add("pre-push")
   for hname in sorted(PASSTHROUGH_CLIENT_HOOKS):
    cur_h=pre_ext_entries.get(hname)
    if cur_h is not None and cur_h[0]=="file" and _is_modified_managed_hook_bytes(cur_h[1][0]):raise RuntimeError(f"modified workbench passthrough hook conflict at {ext_hooks_dir/hname}; preserving customized hook untouched")
    cur_is_managed=bool(cur_h is not None and cur_h[0]=="file" and len(cur_h[1][0])<=4096 and _is_valid_managed_hook_text(cur_h[1][0].decode("utf-8",errors="replace")))
    if cur_h is None or cur_is_managed:
     pt_txt=_external_dir_passthrough_script(ext_src_spec,hname)
     if not _is_valid_managed_hook_text(pt_txt):raise RuntimeError(f"generated passthrough script for {hname} failed template validation")
     pt_bytes=pt_txt.encode("utf-8");_atomic_write_at_dirfd(ext_dir_fd,hname,pt_bytes,0o755);mutated_ext_names.add(hname)
   if not os.path.samestat(os.fstat(ext_dir_fd),os.lstat(ext_hooks_dir)):raise RuntimeError(f"concurrent replacement detected on Git hooks dispatcher directory: {ext_hooks_dir}")
   os.fsync(ext_dir_fd)
  except BaseException as stage_exc:
   rb_errs=_rollback_ext_dir_mutations()
   if rb_errs:
    if isinstance(stage_exc,(KeyboardInterrupt,SystemExit)):raise
    raise RuntimeError(f"hook dispatcher install failed ({stage_exc}); rollback incomplete: {'; '.join(rb_errs)}")from stage_exc
   raise
  cfg_git_base=(["git","--git-dir",historical_wt_gd]if(historical_scope=="--worktree" and historical_wt_gd)else["git","-C",rp]);rec_ext_cb=selected_ext_chained if selected_ext_chained else "none";meta_doc:Dict[str,Any]={"previous_local_hooks_path":historical_prev_hp,"config_scope":historical_scope,"installed_hooks_path":str(ext_hooks_dir),"external_source_hooks_dir":ext_src_spec,"chained_backup":rec_ext_cb,}
  if historical_wt_gd:meta_doc["worktree_git_dir"]=historical_wt_gd
  meta_bytes=(json.dumps(meta_doc,indent=2,sort_keys=True)+"\n").encode("utf-8")
  try:
   rc=subprocess.run(cfg_git_base+["config",historical_scope,"core.hooksPath",str(ext_hooks_dir)],capture_output=True,text=True,env=clean_env,timeout=5,)
   if rc.returncode!=0:raise RuntimeError(f"git config {historical_scope} core.hooksPath failed: {(rc.stderr or rc.stdout).strip()}")
   eff_hd=resolve_effective_hooks_dir(rp)
   if eff_hd is None or os.path.realpath(eff_hd)!=os.path.realpath(ext_hooks_dir):raise RuntimeError(f"effective core.hooksPath for {rp} resolves to {eff_hd} instead of {ext_hooks_dir}")
   _atomic_write_at_dirfd(ext_dir_fd,meta_file.name,meta_bytes,0o600);mutated_ext_names.add(meta_file.name);os.fsync(ext_dir_fd)
   if not os.path.samestat(os.fstat(ext_dir_fd),os.lstat(ext_hooks_dir)):raise RuntimeError(f"concurrent replacement detected on Git hooks dispatcher directory: {ext_hooks_dir}")
   record_repo_hook_install(rp,ext_hooks_dir,chained_backup=rec_ext_cb,worktree_git_dir=historical_wt_gd)
  except BaseException as exc:
   expected_pre=pre_call_hp or ""
   try:cur_now=_git_config_get_strict(cfg_git_base+["config",historical_scope,"--get","core.hooksPath"],clean_env)
   except RuntimeError:cur_now="<unknown>"
   if cur_now==expected_pre:cfg_rb_ok=True
   else:
    cfg_rb_ok=False
    try:
     if isinstance(pre_call_hp,str)and pre_call_hp:rb_r=subprocess.run(cfg_git_base+["config",historical_scope,"core.hooksPath",pre_call_hp],capture_output=True,text=True,env=clean_env,timeout=5);rb_exit_ok=rb_r.returncode==0
     else:rb_r=subprocess.run(cfg_git_base+["config",historical_scope,"--unset","core.hooksPath"],capture_output=True,text=True,env=clean_env,timeout=5);rb_exit_ok=rb_r.returncode in(0,5)
     if rb_exit_ok:ver_after=_git_config_get_strict(cfg_git_base+["config",historical_scope,"--get","core.hooksPath"],clean_env);cfg_rb_ok=(ver_after==expected_pre)
    except(OSError,subprocess.SubprocessError,RuntimeError):cfg_rb_ok=False
   if cfg_rb_ok:
    rb_errs2=_rollback_ext_dir_mutations()
    if rb_errs2:
     if isinstance(exc,(KeyboardInterrupt,SystemExit)):raise
     raise RuntimeError(f"failed configuring external worktree hooks dispatcher ({exc}); rollback incomplete: {'; '.join(rb_errs2)}")from exc
   else:
    try:_atomic_write_at_dirfd(ext_dir_fd,meta_file.name,meta_bytes,0o600);os.fsync(ext_dir_fd)
    except OSError:pass
    if isinstance(exc,(KeyboardInterrupt,SystemExit)):raise
    raise RuntimeError(f"failed configuring external worktree hooks dispatcher ({exc}); " f"ALSO failed restoring {historical_scope} core.hooksPath (preserved active dispatcher and recovery metadata in {ext_hooks_dir})")from exc
   if isinstance(exc,(KeyboardInterrupt,SystemExit)):raise
   raise RuntimeError(f"failed configuring external worktree hooks dispatcher: {exc}")from exc
 finally:
  try:os.close(ext_dir_fd)
  except OSError:pass
  ext_lock_ctx.__exit__(None,None,None)
 info["chained"]=chained_disp;return info
def preserve_local_hooks_for_repo(repo:str|Path,pre_push_bin:str,dry:bool=False)->Dict[str,Any]:
 a=contextlib.nullcontext()if dry else _hold_repo_hooks_lock()
 with a:return _preserve_local_hooks_for_repo_locked(repo,pre_push_bin,dry=dry)
def _preserve_local_hooks_for_repo_locked(repo,pre_push_bin,dry=False):
 rp=str(repo);l=wbconf.git_common_dir(rp)
 if not l:raise RuntimeError(f'not a Git repository: {repo}')
 c=os.path.realpath(l);local_hooks_dir=Path(c)/'hooks';d=local_hooks_dir/'.wb-preserved-hookspath.json';e=wbconf.scrub_git_context_env(_no_replace_env());f=_git_config_get_strict(['git','--git-dir',c,'config','--local','--get','core.hooksPath'],e)or None;b=None;a=f
 if d.is_file()and(not d.is_symlink()):
  b=d.read_bytes();j=json.loads(b.decode('utf-8'))
  if isinstance(j,dict)and 'previous_local_hooks_path' in j:a=j['previous_local_hooks_path']
 n=_is_our_managed_hook(local_hooks_dir/'pre-push');g=install_pre_push_hook_at(local_hooks_dir,pre_push_bin,dry=dry)
 if not dry:
  h=Path(g['chained']).name if g.get('chained')else 'none'
  try:
   rc=subprocess.run(['git','--git-dir',c,'config','--local','core.hooksPath',str(local_hooks_dir)],capture_output=True,text=True,env=e,timeout=5)
   if rc.returncode!=0:raise RuntimeError(f'git config --local core.hooksPath failed: {(rc.stderr or rc.stdout).strip()}')
   eff_hd=resolve_effective_hooks_dir(rp)
   if eff_hd is None or os.path.realpath(eff_hd)!=os.path.realpath(local_hooks_dir):raise RuntimeError(f'effective core.hooksPath for {rp} resolves to {eff_hd} instead of {local_hooks_dir} (overridden by higher-precedence --worktree or environment Git config)')
   wbconf.atomic_write_json(d,{'previous_local_hooks_path':a,'installed_hooks_path':str(local_hooks_dir),'chained_backup':h},fsync_parent=True);record_repo_hook_install(c,local_hooks_dir,chained_backup=h)
  except BaseException as exc:
   try:m=_git_config_get_strict(['git','--git-dir',c,'config','--local','--get','core.hooksPath'],e)or None
   except RuntimeError:m='<unknown>'
   if m==f:i=True
   else:
    try:
     if isinstance(f,str)and f:k=subprocess.run(['git','--git-dir',c,'config','--local','core.hooksPath',f],capture_output=True,text=True,env=e,timeout=5);i=k.returncode==0
     else:k=subprocess.run(['git','--git-dir',c,'config','--local','--unset','core.hooksPath'],capture_output=True,text=True,env=e,timeout=5);i=k.returncode in(0,5)
    except(OSError,subprocess.SubprocessError):i=False
   if i:
    if b is not None:
     try:d.write_bytes(b)
     except OSError:pass
    else:d.unlink(missing_ok=True)
    if not n:uninstall_pre_push_hook_at(local_hooks_dir,recorded_chained=h)
   else:
    try:wbconf.atomic_write_json(d,{'previous_local_hooks_path':a,'installed_hooks_path':str(local_hooks_dir),'chained_backup':h},fsync_parent=True)
    except OSError:pass
   if isinstance(exc,(KeyboardInterrupt,SystemExit)):raise
   raise RuntimeError(f'failed persisting preserved local hooks metadata: {exc}')from exc
 g['local_hooks_dir']=str(local_hooks_dir);return g
def uninstall_repo_pre_push_hook(repo:str|Path,hooks_dir:Path,dry:bool=False,_registry_locked:bool=False,recorded_chained:Optional[str]=None,worktree_git_dir:str='',fallback_prev_hooks_path:Any=_UNSET,fallback_config_scope:str='--local')->bool:
 a=contextlib.nullcontext()if dry or _registry_locked else _hold_repo_hooks_lock()
 with a:return _uninstall_repo_pre_push_hook_locked(repo,hooks_dir,dry=dry,_registry_locked=True,recorded_chained=recorded_chained,worktree_git_dir=worktree_git_dir,fallback_prev_hooks_path=fallback_prev_hooks_path,fallback_config_scope=fallback_config_scope)
def _uninstall_repo_pre_push_hook_locked(repo,hooks_dir,dry=False,_registry_locked=True,recorded_chained=None,worktree_git_dir='',fallback_prev_hooks_path=_UNSET,fallback_config_scope='--local'):
 k=hooks_dir/'.wb-preserved-hookspath.json';l=recorded_chained;d=worktree_git_dir
 if not d:
  o=wbconf.scrub_git_context_env(_no_replace_env())
  try:
   B=subprocess.run(['git','-C',str(repo),'config','--includes','--show-scope','--get-all','core.hooksPath'],capture_output=True,text=True,env=o,timeout=5)
   if B.returncode==0 and B.stdout.strip():
    p=[ln for ln in B.stdout.splitlines()if ln.strip()]
    if p and p[-1].split('\t',1)[0].strip().lower()=='worktree':d=_resolve_repo_worktree_gitdir(str(repo),o)
  except(OSError,subprocess.SubprocessError):pass
 c=_load_verified_admin_preserved_meta(repo,hooks_dir,wt_git_dir=d,_registry_locked=_registry_locked,require_owned=True);q=False;h=False
 if c is None and fallback_prev_hooks_path is not _UNSET:c={'installed_hooks_path':str(hooks_dir),'previous_local_hooks_path':fallback_prev_hooks_path,'config_scope':fallback_config_scope}
 if c is not None:
  if isinstance(c.get('chained_backup'),str):l=c['chained_backup']
  if isinstance(c.get('worktree_git_dir'),str)and c['worktree_git_dir']:d=c['worktree_git_dir']
  q=bool(c.get('external_source_hooks_dir'))
 r,f=_canonical_repo_and_git_dir(repo);w=_is_hooks_dir_registered_for_repo(f,r,hooks_dir,wt_git_dir=d,_locked=_registry_locked);s=bool(f and _is_git_admin_managed_hooks_dir(f,hooks_dir,wt_git_dir=d))
 if c is None and(not w)and(not s):return False
 e=False
 if not s:
  m=_repo_hooks_registry_path()
  if m.is_file()and(not m.is_symlink()):
   x=os.path.realpath(hooks_dir);y=os.path.realpath(d)if d else '';z=y or f or r or os.path.realpath(str(repo))
   for i in _load_repo_hooks_registry_strict(m):
    if i.get('hooks_dir')!=x:continue
    t=i.get('worktree_git_dir')or i.get('git_dir')or i.get('repo')or ''
    if t and t!=z:e=True;break
 _q=contextlib.nullcontext()if dry or e else _hold_hooks_dir_lock(hooks_dir)
 with _q:
  if not e:uninstall_pre_push_hook_at(hooks_dir,dry=True,recorded_chained=l)
  a=[];A='--local';b={};g=''
  if c is not None:
   if dry:h=True
   else:
    b=wbconf.scrub_git_context_env(_no_replace_env());A=str(c.get('config_scope')or '--local')
    if A not in('--local','--worktree'):A='--local'
    if A=='--worktree':a=['git','--git-dir',d]if d and os.path.isdir(d)else['git','-C',str(repo)]
    else:a=['git','--git-dir',f]if f else['git','-C',str(repo)]
    u=str(c.get('installed_hooks_path')or '');j=c.get('previous_local_hooks_path');g=_git_config_get_strict(a+['config',A,'--get','core.hooksPath'],b)
    if g and u and(os.path.realpath(os.path.expanduser(g))==os.path.realpath(u)):
     if isinstance(j,str)and j:
      C=subprocess.run(a+['config',A,'core.hooksPath',j],capture_output=True,text=True,env=b,timeout=5)
      if C.returncode!=0:raise RuntimeError(f'failed restoring {A} core.hooksPath: {(C.stderr or C.stdout).strip()}')
      n=_git_config_get_strict(a+['config',A,'--get','core.hooksPath'],b)
      if n!=j:raise RuntimeError(f'verification failed after restoring {A} core.hooksPath')
     else:
      D=subprocess.run(a+['config',A,'--unset','core.hooksPath'],capture_output=True,text=True,env=b,timeout=5)
      if D.returncode not in(0,5):raise RuntimeError(f'failed unsetting {A} core.hooksPath: {(D.stderr or D.stdout).strip()}')
      n=_git_config_get_strict(a+['config',A,'--get','core.hooksPath'],b)
      if n:raise RuntimeError(f'{A} core.hooksPath remained set after --unset')
     h=True
  try:_y=True if dry and(not e)else False if e else uninstall_pre_push_hook_at(hooks_dir,dry=False,recorded_chained=l)
  except BaseException:
   if h and(not dry)and g and a:subprocess.run(a+['config',A,'core.hooksPath',g],check=False,capture_output=True,text=True,env=b,timeout=5)
   raise
  if not dry:
   if c is not None and k.is_file()and(not k.is_symlink()):k.unlink(missing_ok=True)
   if q and(not e)and hooks_dir.is_dir()and(not hooks_dir.is_symlink()):
    for v in list(hooks_dir.iterdir()):
     if _is_our_managed_hook(v):
      try:v.unlink()
      except OSError:pass
    try:hooks_dir.rmdir()
    except OSError:pass
   _unrecord_repo_hook_install(repo,hooks_dir,_locked=_registry_locked,worktree_git_dir=d)
 return bool(_y or h or e)
def managed_git_hooks_dir(share_dir:Optional[Path]=None)->Path:
 if share_dir is not None:return share_dir/"git-hooks"
 return Path(os.path.expanduser("~/.local/share/factorio-workbench"))/"git-hooks"
def is_inherited_global_hooks_dir(repo:str|Path,hooks_dir:Path)->bool:
 a=os.path.realpath(hooks_dir)
 if a==os.path.realpath(managed_git_hooks_dir()):return True
 try:
  h,b=resolve_global_configured_hooks_dir(Path(os.path.expanduser('~')))
  if b is not None and a==os.path.realpath(b):return True
 except RuntimeError:pass
 c=str(repo);d=wbconf.git_common_dir(c)
 if d and a==os.path.realpath(Path(d)/'hooks'):return False
 f=_no_replace_env()
 try:
  r=subprocess.run(['git','-C',c,'config','--includes','--show-scope','--get-all','core.hooksPath'],capture_output=True,text=True,env=f,timeout=5)
  if r.returncode==0 and r.stdout.strip():
   e=[ln for ln in r.stdout.splitlines()if ln.strip()]
   if e:
    g=e[-1].split('\t',1)[0].strip().lower()
    if g in('local','worktree'):return False
 except(OSError,subprocess.SubprocessError):pass
 return True
def resolve_effective_hooks_dir(repo:str|Path,ignore_dir:Optional[Path]=None)->Optional[Path]:
 rp=str(repo);d=wbconf.git_common_dir(rp)
 if not d:return None
 e=resolve_worktree_toplevel(rp);g=Path(e)if e else Path(d)
 try:
  r=subprocess.run(["git","-C",rp,"config","-z","--path","--get","core.hooksPath"],capture_output=True,text=False,env=_no_replace_env(),timeout=5,)
  if r.returncode not in(0,1):return None
  if r.returncode==1 and(r.stderr or b"").strip():return None
  if r.returncode==0 and r.stdout:
   f=[b.decode("utf-8",errors="surrogateescape")for b in r.stdout.split(b"\x00")if b]
   if f:
    h=f[-1]
    if any(c in h for c in("\r","\n","\x00")):raise RuntimeError(f"refused core.hooksPath containing CR/LF/NUL control characters in {rp}")
    a=Path(os.path.expanduser(h))
    if not a.is_absolute():a=g/a
    if ignore_dir is None or os.path.realpath(a)!=os.path.realpath(ignore_dir):return a
 except RuntimeError:raise
 except(OSError,subprocess.SubprocessError):return None
 return Path(d)/"hooks"
def _is_our_managed_hook(path):
 if not path.is_file()or path.is_symlink():return False
 try:
  a=path.lstat()
  if not stat.S_ISREG(a.st_mode)or a.st_size>4096:return False
  with open(path,encoding='utf-8',errors='replace')as f:b=f.read(4096)
  return _is_valid_managed_hook_text(b)
 except OSError:return False
def _is_our_managed_pre_push_wrapper(path):
 if not path.is_file()or path.is_symlink():return False
 try:
  b=path.lstat()
  if not stat.S_ISREG(b.st_mode)or b.st_size>4096:return False
  with open(path,encoding='utf-8',errors='replace')as f:c=f.read(4096)
  d=c.replace('\r\n','\n');a=d.split('\n');return len(a)>=4 and a[0]=='#!/bin/sh' and(a[1]==HOOK_MARKER)and _is_valid_managed_hook_text(c)
 except OSError:return False
def _is_active_managed_pre_push(path):
 if not _is_our_managed_pre_push_wrapper(path)or not os.access(path,os.X_OK):return False
 try:
  with open(path,encoding='utf-8',errors='replace')as f:d=f.read(4096).replace('\r\n','\n')
  a=d.split('\n');c=shlex.split(a[-2]);b=c[1]if len(c)>=2 else '';return bool(b and os.path.isfile(b)and os.access(b,os.X_OK))
 except(OSError,ValueError):return False
def _wrapper_script(pre_push_bin,chained_name='',external_hooks_dir='',chained_exec=None,chained_kind=None,chained_target=''):
 _reject_control_chars_in_hook_spec(pre_push_bin,'pre-push binary path');_reject_control_chars_in_hook_spec(chained_name,'chained backup name');_reject_control_chars_in_hook_spec(external_hooks_dir,'external hooks directory');d=chained_name if chained_name else 'none';a=['#!/bin/sh',HOOK_MARKER,f'# wb-chained-backup: {d}']
 if d!='none' and chained_exec is not None:a.append(f"# wb-chained-exec: {('1' if chained_exec else '0')}")
 if d!='none' and chained_kind in('file','symlink'):
  a.append(f'# wb-chained-kind: {chained_kind}')
  if chained_kind=='symlink' and chained_target:c=chained_target.encode('utf-8',errors='surrogateescape').hex();a.append(f'# wb-chained-target-hex: {c}')
 if external_hooks_dir:a.append(f'# wb-chained-external-dir: {external_hooks_dir}')
 a.append(f'exec {shlex.quote(pre_push_bin)} run --invoked-hook "$0" -- "$@"');a.append('');b=NL.join(a)
 if len(b.encode('utf-8',errors='surrogateescape'))>4096:raise ValueError('generated pre-push wrapper exceeds 4096-byte budget')
 return b
def _parse_managed_pre_push_wrapper_meta(path):
 if not _is_our_managed_hook(path):return None
 try:e=path.read_bytes()
 except OSError:return None
 if len(e)>4096:return None
 f=e.decode('utf-8',errors='replace');b={'has_backup':False,'backup_path':None,'chained_exec':None,'chained_kind':None,'chained_target':'','external_dir':None}
 for c in f.splitlines():
  if c.startswith('# wb-chained-backup:'):
   b['has_backup']=True;a=c.split(':',1)[1].strip()
   if a and a!='none' and('/' not in a)and a.startswith('pre-push.wb-chained'):b['backup_path']=path.parent/a
  elif c.startswith('# wb-chained-exec:'):
   a=c.split(':',1)[1].strip()
   if a in('0','1'):b['chained_exec']=a=='1'
  elif c.startswith('# wb-chained-kind:'):
   a=c.split(':',1)[1].strip()
   if a in('file','symlink'):b['chained_kind']=a
  elif c.startswith('# wb-chained-target-hex:'):
   d=c.split(':',1)[1].strip()
   if d and len(d)%2==0 and re.fullmatch('[0-9a-f]+',d):
    try:b['chained_target']=bytes.fromhex(d).decode('utf-8',errors='surrogateescape')
    except ValueError:pass
  elif c.startswith('# wb-chained-external-dir:'):
   a=c.split(':',1)[1].strip()
   if a:b['external_dir']=a
 return b
def _read_recorded_chained_kind_and_target(path):
 m=_parse_managed_pre_push_wrapper_meta(path);return(m['chained_kind'],m['chained_target'])if m is not None else(None,'')
def _read_recorded_chained_exec(path):
 m=_parse_managed_pre_push_wrapper_meta(path);return m['chained_exec']if m is not None else None
def _read_recorded_external_hooks_dir(path):
 m=_parse_managed_pre_push_wrapper_meta(path);return m['external_dir']if m is not None else None
def _read_recorded_chained_backup(path):
 m=_parse_managed_pre_push_wrapper_meta(path);return(bool(m['has_backup']),m['backup_path'])if m is not None else(False,None)
def _passthrough_script(hook_name):
 return NL.join(['#!/bin/sh',PASSTHROUGH_MARKER,'common=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || git rev-parse --git-common-dir 2>/dev/null || true)','[ -n "$common" ] || exit 0',f'local_hook="$common/hooks/{hook_name}"','if [ -f "$local_hook" ] && [ -x "$local_hook" ] && [ "$local_hook" != "$0" ]; then','  exec "$local_hook" "$@"','fi','exit 0',''])
def _list_chained_backups(hooks_dir):
 e=[]
 if not os.path.isdir(hooks_dir):return[]
 try:
  with os.scandir(hooks_dir)as c:
   for d in c:
    b=d.name
    if b=='pre-push.wb-chained':e.append((1,hooks_dir/b))
    elif b.startswith('pre-push.wb-chained.'):
     a=b[len('pre-push.wb-chained.'):]
     if a.isdigit()and int(a)>=2:e.append((int(a),hooks_dir/b))
 except OSError:return[]
 e.sort(key=lambda pair:pair[0]);return[p for f,p in e]
def _next_chained_backup_slot(hooks_dir,existing_backups=None):
 b=existing_backups if existing_backups is not None else _list_chained_backups(hooks_dir);c=hooks_dir/'pre-push.wb-chained'
 if not b and(not os.path.lexists(c)):return c
 d={1}
 for p in b:
  if p.name.startswith('pre-push.wb-chained.'):
   a=p.name[len('pre-push.wb-chained.'):]
   if a.isdigit():d.add(int(a))
 idx=max(d)+1
 while os.path.lexists(hooks_dir/f'pre-push.wb-chained.{idx}'):idx+=1
 return hooks_dir/f'pre-push.wb-chained.{idx}'
def install_pre_push_hook_at(hooks_dir:Path,pre_push_bin:str,dry:bool=False,on_mutated:Optional[Callable[[Path],None]]=None,on_before_mutate:Optional[Callable[[Path,Optional[Path]],None]]=None,external_hooks_dir:str='')->Dict[str,Any]:
 r=contextlib.nullcontext()if dry else _hold_hooks_dir_lock(hooks_dir)
 with r:
  x=hooks_dir/'pre-push'
  if _is_modified_managed_hook(x):raise RuntimeError(f'modified workbench hook wrapper conflict at {x}; preserving customized hook untouched')
  e=None;g='';b=None;a=None;c=''
  if _is_our_managed_pre_push_wrapper(x):
   s,y=_read_recorded_chained_backup(x);b=_read_recorded_chained_exec(x);a,c=_read_recorded_chained_kind_and_target(x)
   if s:
    if y is not None and(not os.path.lexists(y)):raise RuntimeError(f'recorded chained pre-push backup is missing ({y}); refusing reinstall so missing backup reference is preserved')
    g=y.name if y is not None else ''
    if y is not None:
     if b is None:b=bool(y.is_file()and os.access(y,os.X_OK))
     if a is None:
      if y.is_symlink():a='symlink';c=os.readlink(y)
      elif y.is_file():a='file'
   else:
    k=_list_chained_backups(hooks_dir);g=k[-1].name if k else ''
    if k:
     f=k[-1]
     if b is None:b=bool(f.is_file()and os.access(f,os.X_OK))
     if a is None:
      if f.is_symlink():a='symlink';c=os.readlink(f)
      elif f.is_file():a='file'
  elif os.path.lexists(x):
   l=x.lstat()
   if stat.S_ISLNK(l.st_mode):a='symlink';c=os.readlink(x);b=bool(x.is_file()and os.access(x,os.X_OK))
   elif stat.S_ISREG(l.st_mode):a='file';b=bool(l.st_mode&73!=0)
   else:b=False
   n=_list_chained_backups(hooks_dir);h=n[-1]if n else None;m=False
   if h is not None:
    if x.is_symlink()and h.is_symlink():
     try:m=os.readlink(x)==os.readlink(h)
     except OSError:m=False
    elif x.is_file()and(not x.is_symlink())and h.is_file()and(not h.is_symlink()):t=l.st_mode&4095;u=h.lstat().st_mode&4095;m=t==u and x.read_bytes()==h.read_bytes()
   if m and h is not None:g=h.name
   else:e=_next_chained_backup_slot(hooks_dir,n);g=e.name
  o=_wrapper_script(pre_push_bin,g,external_hooks_dir=external_hooks_dir,chained_exec=b if g else None,chained_kind=a if g else None,chained_target=c if g and a=='symlink' else '')
  if not _is_valid_managed_hook_text(o):raise RuntimeError(f'generated pre-push wrapper for {x} failed template validation')
  p=str(hooks_dir/g)if g else ''
  if dry:return{'hook':str(x),'chained':p,'preserved':e is not None}
  if hooks_dir.is_symlink()or(os.path.lexists(hooks_dir)and(not hooks_dir.is_dir())):raise RuntimeError(f'refused symlinked or non-directory Git hooks directory: {hooks_dir}')
  hooks_dir.mkdir(parents=True,exist_ok=True);q=os.open(str(hooks_dir),os.O_RDONLY|getattr(os,'O_DIRECTORY',0)|getattr(os,'O_NOFOLLOW',0))
  try:
   if not os.path.samestat(os.fstat(q),os.lstat(hooks_dir)):raise RuntimeError(f'concurrent replacement on Git hooks directory: {hooks_dir}')
  finally:os.close(q)
  j,v=tempfile.mkstemp(prefix='.pre-push.',suffix='.tmp',dir=str(hooks_dir));i=Path(v);w=o.encode('utf-8')
  try:
   try:os.fchmod(j,384);wbconf.write_all_bytes(j,w);os.fsync(j);os.fchmod(j,493)
   finally:os.close(j)
   if os.environ.get('WB_SIMULATE_HOOK_WRITE_FAIL')=='1':raise OSError('Simulated pre-push wrapper staging failure')
   d=None
   if e is not None and os.path.lexists(x):
    if on_before_mutate is not None:on_before_mutate(e,x)
    _create_backup_noreplace('pre-push',e.name,hooks_dir=hooks_dir);d=e
   try:
    if on_before_mutate is not None:on_before_mutate(x,i)
    os.replace(i,x)
   except BaseException:
    if d is not None and os.path.lexists(d):
     if not os.path.lexists(x):os.replace(d,x)
     else:d.unlink(missing_ok=True)
    raise
   if d is not None and on_mutated is not None:on_mutated(d)
   if on_mutated is not None:on_mutated(x)
   wbconf.fsync_dir(hooks_dir)
  finally:
   if os.path.lexists(i):i.unlink(missing_ok=True)
  return{'hook':str(x),'chained':p,'preserved':e is not None}
def _validate_recorded_chained_backup_err(wrapper_p,rec_p):
 try:b=rec_p.lstat()
 except OSError:return f'recorded chained pre-push backup is missing ({rec_p})'
 f,c=_read_recorded_chained_kind_and_target(wrapper_p)if wrapper_p is not None and wrapper_p.is_file()else(None,'');d=_read_recorded_chained_exec(wrapper_p)if wrapper_p is not None and wrapper_p.is_file()else None
 if f=='symlink':
  if not stat.S_ISLNK(b.st_mode):return f'recorded symlink chained pre-push backup changed entry type ({rec_p})'
  try:e=os.readlink(rec_p)
  except OSError:e=''
  if c and e!=c:return f'recorded symlink chained pre-push backup target changed ({rec_p})'
  try:a=rec_p.stat()
  except OSError:
   if d is True or not c:return f'recorded symlink chained pre-push backup is dangling ({rec_p})'
   a=None
  if a is not None and(not stat.S_ISREG(a.st_mode)):return f'recorded symlink chained pre-push backup points to non-regular file ({rec_p})'
 elif wrapper_p is None and stat.S_ISLNK(b.st_mode):
  try:a=rec_p.stat()
  except OSError:return f'recorded symlink chained pre-push backup is dangling ({rec_p})'
  if not stat.S_ISREG(a.st_mode):return f'recorded symlink chained pre-push backup points to non-regular file ({rec_p})'
 else:
  if stat.S_ISLNK(b.st_mode):return f'recorded regular-file chained pre-push backup was replaced by a symlink ({rec_p})'
  if not stat.S_ISREG(b.st_mode):return f'recorded chained pre-push backup is not a regular file ({rec_p})'
 if d is True and(not os.access(rec_p,os.X_OK)):return f'recorded executable chained pre-push backup lost execute permission ({rec_p})'
 return None
def uninstall_pre_push_hook_at(hooks_dir:Path,dry:bool=False,recorded_chained:Optional[str]=None,on_mutated:Optional[Callable[[Path],None]]=None,on_before_mutate:Optional[Callable[[Path,Optional[Path]],None]]=None)->bool:
 g=contextlib.nullcontext()if dry else _hold_hooks_dir_lock(hooks_dir)
 with g:
  i=hooks_dir/'pre-push'
  if _is_modified_managed_hook(i):raise RuntimeError(f'modified workbench hook wrapper conflict at {i}; preserving customized hook untouched')
  d=_list_chained_backups(hooks_dir);h=_is_our_managed_pre_push_wrapper(i);a=None;f=False
  if recorded_chained is not None:
   f=True
   if recorded_chained and recorded_chained!='none' and('/' not in recorded_chained)and recorded_chained.startswith('pre-push.wb-chained'):a=hooks_dir/recorded_chained
  if h:
   e,c=_read_recorded_chained_backup(i)
   if not e and f:e=True;c=a
   b=None
   if e:
    if c is not None:
     k=_validate_recorded_chained_backup_err(i,c)
     if k:raise RuntimeError(f'{k}; retaining wrapper at {i} and registry entry for recovery')
     b=c
   elif d:
    m=_validate_recorded_chained_backup_err(i,d[-1])
    if m:raise RuntimeError(f'{m}; retaining wrapper at {i} and registry entry for recovery')
    b=d[-1]
   if dry:return True
   if b is not None:
    if on_before_mutate is not None:on_before_mutate(i,b);on_before_mutate(b,None)
    os.replace(b,i)
    if on_mutated is not None:on_mutated(b);on_mutated(i)
   else:
    if on_before_mutate is not None:on_before_mutate(i,None)
    i.unlink()
    if on_mutated is not None:on_mutated(i)
   wbconf.fsync_dir(hooks_dir);return True
  if a is not None and(not os.path.lexists(i)):
   j=_validate_recorded_chained_backup_err(None,a)
   if j:raise RuntimeError(f'{j}; retaining registry entry for recovery')
   if dry:return True
   if on_before_mutate is not None:on_before_mutate(i,a);on_before_mutate(a,None)
   os.replace(a,i);wbconf.fsync_dir(hooks_dir)
   if on_mutated is not None:on_mutated(a);on_mutated(i)
   return True
  return False
def _git_env_for_home(home_dir):
 a=dict(os.environ);a['HOME']=str(home_dir)
 if 'XDG_CONFIG_HOME' not in a:a['XDG_CONFIG_HOME']=str(home_dir/'.config')
 return a
def resolve_global_configured_hooks_dir(home_dir:Path)->Tuple[str,Optional[Path]]:
 e=_git_env_for_home(home_dir);g=Path(os.path.expanduser(e.get("XDG_CONFIG_HOME")or str(home_dir/".config")));h=[g/"git"/"config",home_dir/".gitconfig"];a=""
 for cf in h:
  if not cf.exists()and not cf.is_symlink():continue
  try:r=subprocess.run(["git","config","-z","--file",str(cf),"--includes","--get-all","core.hooksPath"],capture_output=True,text=False,env=e,timeout=5,)
  except(OSError,subprocess.SubprocessError)as exc:raise RuntimeError(f"git config --file {cf} core.hooksPath failed: {exc}")from exc
  if r.returncode==1 and not(r.stderr or b"").strip():continue
  if r.returncode!=0:err_s=((r.stderr or b"")or(r.stdout or b"")).decode("utf-8",errors="replace").strip();raise RuntimeError(f"git config --file {cf} core.hooksPath failed (exit {r.returncode}): {err_s}")
  d=[b.decode("utf-8",errors="surrogateescape")for b in(r.stdout or b"").split(b"\x00")if b]
  for v_item in d:
   if any(c in v_item for c in("\r","\n","\x00")):raise RuntimeError(f"refused global core.hooksPath containing CR/LF/NUL control characters in {cf}")
  if d:a=d[-1]
 if not a:return "",None
 f=os.path.expanduser(a);return a,(Path(f)if os.path.isabs(f)else None)
def inspect_global_pre_push_hook(home_dir:Optional[Path]=None,timeout:float=0.25)->str:
 if str(wbconf.load().get('git_hooks_mode')or 'global').strip().lower()=='repo':return ''
 h=home_dir if home_dir is not None else Path(os.path.expanduser('~'));i=Path(os.path.expanduser(os.environ.get('XDG_CONFIG_HOME')or str(h/'.config')));b=i/'git'/'config';c=h/'.gitconfig';m=None;d=False
 for a in(b,c):
  if a.is_file():
   e,j=_parse_local_git_config_hooks_path(str(a))
   if e is not None:m=e
   if j:d=True
 if d:
  if timeout<=0:return ''
  k=_git_env_for_home(h)
  for a in(b,c):
   if not a.is_file():continue
   try:
    r=subprocess.run(['git','config','--file',str(a),'--includes','--get-all','core.hooksPath'],capture_output=True,text=True,env=k,timeout=timeout);f=[ln.strip()for ln in(r.stdout or '').splitlines()if ln.strip()]
    if r.returncode==0 and f:m=f[-1]
   except subprocess.TimeoutExpired:return '[deferred: use --deep]'
   except(OSError,subprocess.SubprocessError):pass
 if not m:return 'UNGATED GLOBAL HOOKS: global core.hooksPath is not configured (run ./install.sh)'
 g=os.path.expanduser(m)
 if not os.path.isabs(g):return f'UNGATED GLOBAL HOOKS: global core.hooksPath is relative ({m!r})'
 n=Path(g)
 if not _is_active_managed_pre_push(n/'pre-push'):return f"UNGATED GLOBAL HOOKS: {n/'pre-push'} is missing or non-executable (run ./install.sh)"
 return ''
def hook_inventory_paths_for_dir(hooks_dir:Path)->List[Path]:a=_list_chained_backups(hooks_dir);b=_next_chained_backup_slot(hooks_dir,a);return[hooks_dir/"pre-push"]+a+[b]
def _global_wrapped_registry_path(share_dir):
 return share_dir/'git-hooks-wrapped.json'
def _load_tracked_global_wrapped_entries(share_dir):
 reg_p=_global_wrapped_registry_path(share_dir)
 if reg_p.is_symlink():raise RuntimeError(f'refused symlinked global wrapped hooks registry: {reg_p}')
 if not reg_p.exists():return[]
 try:
  d=json.loads(reg_p.read_text(encoding='utf-8'))
  if not isinstance(d,list):raise ValueError('global wrapped hooks registry must be a JSON list')
  c=[]
  for b in d:
   if isinstance(b,str)and b:c.append({'hooks_dir':b})
   elif isinstance(b,dict)and isinstance(b.get('hooks_dir'),str)and b['hooks_dir']:
    a={'hooks_dir':str(b['hooks_dir'])}
    if isinstance(b.get('chained_backup'),str)and b['chained_backup']:a['chained_backup']=str(b['chained_backup'])
    c.append(a)
   else:raise ValueError('invalid global wrapped hooks registry entry')
  return c
 except(OSError,ValueError)as exc:raise RuntimeError(f'corrupted global wrapped hooks registry {reg_p}: {exc}')from exc
def load_tracked_global_wrapped_dirs(share_dir:Path)->List[str]:return[e["hooks_dir"]for e in _load_tracked_global_wrapped_entries(share_dir)]
def _record_global_wrapped_dir(share_dir,hooks_dir,chained_backup='none',on_mutated=None,on_before_mutate=None):
 k=_global_wrapped_registry_path(share_dir);j=_load_tracked_global_wrapped_entries(share_dir);f=os.path.realpath(str(hooks_dir));c=chained_backup if chained_backup else 'none';g=False;d=False
 for e in j:
  if e['hooks_dir']==f:
   g=True
   if e.get('chained_backup')!=c:e['chained_backup']=c;d=True
   break
 if not g:j.append({'hooks_dir':f,'chained_backup':c});d=True
 if d:
  share_dir.mkdir(parents=True,exist_ok=True);a,h=tempfile.mkstemp(prefix=f'.{k.name}.',suffix='.tmp',dir=str(share_dir));b=Path(h);i=(json.dumps(j,indent=2,sort_keys=True)+'\n').encode('utf-8')
  try:
   try:os.fchmod(a,384);wbconf.write_all_bytes(a,i);os.fsync(a)
   finally:os.close(a)
   if on_before_mutate is not None:on_before_mutate(k,b)
   os.replace(b,k);wbconf.fsync_dir(share_dir)
  finally:
   if os.path.lexists(b):b.unlink(missing_ok=True)
  if on_mutated is not None:on_mutated(k)
 return[e['hooks_dir']for e in j]
def install_global_git_hooks(home_dir:Path,share_dir:Path,pre_push_bin:str,dry:bool=False,on_mutated:Optional[Callable[[Path],None]]=None,on_before_mutate:Optional[Callable[[Path,Optional[Path]],None]]=None,on_before_gitconfig_hookspath:Optional[Callable[[Path,Path],None]]=None)->Dict[str,Any]:
 e=home_dir/'.gitconfig';w=managed_git_hooks_dir(share_dir);i=_git_env_for_home(home_dir);m=Path(os.path.expanduser(i.get('XDG_CONFIG_HOME')or str(home_dir/'.config')));n=m/'git'/'config'
 if share_dir.is_symlink()or w.is_symlink()or(os.path.lexists(w)and(not w.is_dir())):raise RuntimeError(f'refused symlinked or non-directory managed Git hooks directory: {w}')
 r,f=resolve_global_configured_hooks_dir(home_dir)
 if r:
  if f is None:raise RuntimeError(f'global core.hooksPath is relative ({r!r}); set an absolute core.hooksPath or unset it so workbench pre-push enforcement applies deterministically across repositories')
  if os.path.realpath(f)!=os.path.realpath(w):h=install_pre_push_hook_at(f,pre_push_bin,dry=dry,on_mutated=on_mutated,on_before_mutate=on_before_mutate);j=Path(h['chained']).name if h.get('chained')else 'none';o=load_tracked_global_wrapped_dirs(share_dir)if dry else _record_global_wrapped_dir(share_dir,f,chained_backup=j,on_mutated=on_mutated,on_before_mutate=on_before_mutate);return{'mode':'wrapped-existing','hooks_dir':str(f),'wrapped_dirs':o,'chained_backup':j,'gitconfig':str(e),'detail':h}
 for t in(e,n):
  if t.is_symlink():raise RuntimeError(f'refused writing through symlinked Git config {t} (-> {os.path.realpath(t)}); configure core.hooksPath explicitly in your dotfiles or replace the symlink with a regular file')
 if not dry:
  w.mkdir(parents=True,exist_ok=True);install_pre_push_hook_at(w,pre_push_bin,dry=False,on_mutated=on_mutated,on_before_mutate=on_before_mutate);a=[]
  try:
   for v in PASSTHROUGH_CLIENT_HOOKS:
    c=w/v;k=_passthrough_script(v).encode('utf-8')
    if c.is_file()and(not c.is_symlink())and os.access(c,os.X_OK):
     try:
      if c.read_bytes()==k:continue
     except OSError:pass
    if not os.path.lexists(c)or _is_our_managed_hook(c):
     b,p=tempfile.mkstemp(prefix=f'.{v}.',suffix='.tmp',dir=str(w));d=Path(p)
     try:os.fchmod(b,384);wbconf.write_all_bytes(b,k);os.fsync(b);os.fchmod(b,493)
     except BaseException:os.close(b);d.unlink(missing_ok=True);raise
     os.close(b);a.append((d,c))
   for d,c in a:
    if on_before_mutate is not None:on_before_mutate(c,d)
    os.replace(d,c)
    if on_mutated is not None:on_mutated(c)
  finally:
   for l,s in a:
    if os.path.lexists(l):l.unlink(missing_ok=True)
  if a:wbconf.fsync_dir(w)
  for q in NON_PASSTHROUGH_SPECIAL_HOOKS:
   g=w/q
   if _is_our_managed_hook(g):
    if on_before_mutate is not None:on_before_mutate(g,None)
    g.unlink()
    if on_mutated is not None:on_mutated(g)
  if on_before_gitconfig_hookspath is not None:on_before_gitconfig_hookspath(e,w)
  u=subprocess.run(['git','config','--file',str(e),'core.hooksPath',str(w)],capture_output=True,text=True,env=i,timeout=5)
  if u.returncode!=0:raise RuntimeError(f'git config core.hooksPath failed: {(u.stderr or u.stdout).strip()}')
  if on_mutated is not None:on_mutated(e)
 return{'mode':'global-hooks-path','hooks_dir':str(w),'gitconfig':str(e)}
def uninstall_global_git_hooks(home_dir:Path,share_dir:Path,state_entry:Optional[Dict[str,Any]]=None,on_mutated:Optional[Callable[[Path],None]]=None,on_before_mutate:Optional[Callable[[Path,Optional[Path]],None]]=None)->None:
 gitconfig=home_dir/'.gitconfig';gdir=managed_git_hooks_dir(share_dir);j=_git_env_for_home(home_dir);s=(state_entry or{}).get('mode');g=(state_entry or{}).get('hooks_dir');wrapped_entries=_load_tracked_global_wrapped_entries(share_dir);d={e['hooks_dir']:e.get('chained_backup')for e in wrapped_entries};a=[e['hooks_dir']for e in wrapped_entries]
 for i in(state_entry or{}).get('wrapped_dirs')or[]:
  if isinstance(i,str)and i and(i not in a):a.append(i)
 if s=='wrapped-existing' and isinstance(g,str)and g:
  if g not in a:a.append(g)
  if g not in d and isinstance((state_entry or{}).get('chained_backup'),str):d[g]=str((state_entry or{})['chained_backup'])
 b=[];c=[]
 for k in a:
  wd_p=Path(k);l=d.get(k);f={'hooks_dir':k}
  if l:f['chained_backup']=l
  if not wd_p.is_dir():c.append(f'wrapped global hooks directory unavailable: {wd_p}');b.append(f);continue
  try:uninstall_pre_push_hook_at(wd_p,recorded_chained=l,on_mutated=on_mutated,on_before_mutate=on_before_mutate)
  except(OSError,RuntimeError)as exc:c.append(f'{wd_p}: {exc}');b.append(f)
 m=_global_wrapped_registry_path(share_dir)
 if b:
  share_dir.mkdir(parents=True,exist_ok=True);mfd,mtmp_s=tempfile.mkstemp(prefix=f'.{m.name}.',suffix='.tmp',dir=str(share_dir));mtmp=Path(mtmp_s)
  try:
   try:os.fchmod(mfd,384);wbconf.write_all_bytes(mfd,(json.dumps(b,indent=2,sort_keys=True)+'\n').encode('utf-8'));os.fsync(mfd)
   finally:os.close(mfd)
   if on_before_mutate is not None:on_before_mutate(m,mtmp)
   os.replace(mtmp,m);wbconf.fsync_dir(share_dir)
   if on_mutated is not None:on_mutated(m)
  finally:
   if os.path.lexists(mtmp):mtmp.unlink(missing_ok=True)
 elif m.exists():
  if on_before_mutate is not None:on_before_mutate(m,None)
  m.unlink(missing_ok=True)
  if on_mutated is not None:on_mutated(m)
 if c:raise RuntimeError('failed restoring wrapped global hooks: '+'; '.join(c))
 n=False
 if gitconfig.exists()or gitconfig.is_symlink():
  q=_git_config_get_strict(['git','config','--file',str(gitconfig),'--get','core.hooksPath'],j);h=os.path.expanduser(q)if q else ''
  if h and os.path.realpath(h)==os.path.realpath(gdir):n=True
 if n:
  if gitconfig.is_symlink():raise RuntimeError(f'refused modifying symlinked Git config {gitconfig}')
  if os.path.lexists(str(gitconfig)+'.lock'):raise RuntimeError(f'Git config lockfile exists: {gitconfig}.lock')
  if on_before_mutate is not None:
   gc_mode=gitconfig.lstat().st_mode&0o777;gfd,gtmp_s=tempfile.mkstemp(prefix='.gitconfig.',suffix='.tmp',dir=str(home_dir));gtmp=Path(gtmp_s)
   try:
    try:os.fchmod(gfd,0o600);wbconf.write_all_bytes(gfd,gitconfig.read_bytes());os.fsync(gfd);os.fchmod(gfd,gc_mode)
    finally:os.close(gfd)
    r_pre_u=subprocess.run(['git','config','--file',str(gtmp),'--unset','core.hooksPath'],capture_output=True,text=True,env=j,timeout=5)
    if r_pre_u.returncode not in(0,5):raise RuntimeError(f'git config --unset core.hooksPath failed (exit {r_pre_u.returncode}): {(r_pre_u.stderr or r_pre_u.stdout).strip()}')
    os.chmod(gtmp,gc_mode);on_before_mutate(gitconfig,gtmp)
   finally:
    if os.path.lexists(gtmp):gtmp.unlink(missing_ok=True)
  try:r_un=subprocess.run(['git','config','--file',str(gitconfig),'--unset','core.hooksPath'],capture_output=True,text=True,env=j,timeout=5)
  except(OSError,subprocess.SubprocessError)as exc:raise RuntimeError(f'git config --unset core.hooksPath failed: {exc}')from exc
  if r_un.returncode not in(0,5):raise RuntimeError(f'git config --unset core.hooksPath failed (exit {r_un.returncode}): {(r_un.stderr or r_un.stdout).strip()}')
  r=_git_config_get_strict(['git','config','--file',str(gitconfig),'--get','core.hooksPath'],j)
  if r:
   p=os.path.expanduser(r)
   if os.path.realpath(p)==os.path.realpath(gdir):raise RuntimeError('global core.hooksPath still points to managed git-hooks dir after --unset')
  if on_mutated is not None:on_mutated(gitconfig)
 if gdir.is_dir():
  uninstall_pre_push_hook_at(gdir,on_mutated=on_mutated,on_before_mutate=on_before_mutate)
  for child in list(gdir.iterdir()):
   if _is_our_managed_hook(child):
    try:
     if on_before_mutate is not None:on_before_mutate(child,None)
     child.unlink()
     if on_mutated is not None:on_mutated(child)
    except OSError:pass
  rem_unmgd=sorted(x.name for x in gdir.iterdir())
  if rem_unmgd:
   print(f"Note: preserved unmanaged file(s) in {gdir}: {', '.join(rem_unmgd)}",file=sys.stderr)
   if on_mutated is not None:on_mutated(gdir)
  else:
   try:
    if on_before_mutate is not None:on_before_mutate(gdir,None)
    gdir.rmdir()
    if on_mutated is not None:on_mutated(gdir)
   except OSError:
    if on_mutated is not None and gdir.exists():on_mutated(gdir)
def uninstall_global_pre_push_cli(hooks_dir:Path,dry:bool=False)->bool:
 h=Path(os.path.expanduser('~'));d=Path(os.path.expanduser('~/.local/share/factorio-workbench'));t=managed_git_hooks_dir(d);e=d/'install-state.json'
 if not e.exists():e=d/'manifest.json'
 a=None
 if e.is_file()and(not e.is_symlink()):
  try:
   f=json.loads(e.read_text(encoding='utf-8'))
   if isinstance(f,dict)and isinstance(f.get('git_hooks'),dict):a=f['git_hooks']
  except(OSError,ValueError):pass
 i=_load_tracked_global_wrapped_entries(d);g=h/'.gitconfig';p=_git_env_for_home(h);j=False
 if g.exists()or g.is_symlink():
  k=_git_config_get_strict(['git','config','--file',str(g),'--get','core.hooksPath'],p);b=os.path.expanduser(k)if k else ''
  if b and os.path.realpath(b)==os.path.realpath(t):j=True
 q=bool(t.is_dir()and any((_is_our_managed_hook(c)for c in t.iterdir())));l=_is_our_managed_pre_push_wrapper(hooks_dir/'pre-push');m=bool(j or q or i or l or a)
 if dry:
  r={n['hooks_dir']for n in i};s=list(i)
  if isinstance(a,dict)and a.get('mode')=='wrapped-existing' and isinstance(a.get('hooks_dir'),str)and a['hooks_dir']and a['hooks_dir']not in r:s.append({'hooks_dir':a['hooks_dir'],'chained_backup':a.get('chained_backup')})
  for n in s:
   o=Path(n['hooks_dir'])
   if o.is_dir():uninstall_pre_push_hook_at(o,dry=True,recorded_chained=n.get('chained_backup'))
  if t.is_dir():uninstall_pre_push_hook_at(t,dry=True)
  if l and os.path.realpath(hooks_dir)!=os.path.realpath(t):uninstall_pre_push_hook_at(hooks_dir,dry=True)
  return m
 uninstall_global_git_hooks(h,d,a)
 if _is_our_managed_pre_push_wrapper(hooks_dir/'pre-push'):uninstall_pre_push_hook_at(hooks_dir,dry=False)
 return m
def _verify_and_discover_chained_pre_push_hooks(repo:str,invoked_hook:Optional[str]=None,)->Tuple[List[Path],Optional[str]]:
 candidates:List[Path]=[];b=os.path.realpath(invoked_hook)if invoked_hook else "";a=True
 def _resolve_ext_hook_spec(spec_s:str)->Path:
  exp_s=os.path.expanduser(spec_s)
  if os.path.isabs(exp_s):return Path(exp_s)
  inv_top=resolve_worktree_toplevel(repo);return(Path(inv_top)/exp_s)if inv_top else(Path(repo)/exp_s)
 def _validate_recorded_backup(wrapper_p:Path,rec_p:Path)->Optional[str]:
  try:st_b=rec_p.lstat()
  except OSError:return(f"[wb-pre-push] BLOCKED push: recorded chained pre-push backup is missing ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
  rec_kind,rec_target=_read_recorded_chained_kind_and_target(wrapper_p)
  if rec_kind=="symlink":
   if not stat.S_ISLNK(st_b.st_mode):return(f"[wb-pre-push] BLOCKED push: recorded symlink chained pre-push backup changed entry type ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
   try:cur_target=os.readlink(rec_p)
   except OSError:cur_target=""
   if rec_target and cur_target!=rec_target:return(f"[wb-pre-push] BLOCKED push: recorded symlink chained pre-push backup target changed ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
   try:dst_st=rec_p.stat()
   except OSError:return(f"[wb-pre-push] BLOCKED push: recorded symlink chained pre-push backup is dangling ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
   if not stat.S_ISREG(dst_st.st_mode):return(f"[wb-pre-push] BLOCKED push: recorded symlink chained pre-push backup points to non-regular file ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
  else:
   if stat.S_ISLNK(st_b.st_mode):return(f"[wb-pre-push] BLOCKED push: recorded regular-file chained pre-push backup was replaced by a symlink ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
   if not stat.S_ISREG(st_b.st_mode):return(f"[wb-pre-push] BLOCKED push: recorded chained pre-push backup is not a regular file ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
  if _read_recorded_chained_exec(wrapper_p)is True and not os.access(rec_p,os.X_OK):return(f"[wb-pre-push] BLOCKED push: recorded executable chained pre-push backup lost execute permission ({rec_p}); " f"restore `chmod +x {rec_p}` or reinstall your pre-push hook before pushing.")
  return None
 seen_wraps:Set[str]=set()
 def _collect_hook_or_unwrap(hp:Path,depth:int=0)->Optional[str]:
  if depth>4:return None
  if _is_our_managed_hook(hp):
   rhp=os.path.realpath(hp)
   if rhp in seen_wraps:return None
   seen_wraps.add(rhp);e_sp=_read_recorded_external_hooks_dir(hp);h_rc,r_p=_read_recorded_chained_backup(hp)
   if h_rc:
    if r_p is not None:
     be=_validate_recorded_backup(hp,r_p)
     if be:return be
     candidates.append(r_p)
   elif e_sp is None:
    bks=_list_chained_backups(hp.parent)
    if bks:candidates.append(bks[-1])
   if e_sp is not None:return _collect_hook_or_unwrap(_resolve_ext_hook_spec(e_sp)/"pre-push",depth+1)
   return None
  candidates.append(hp);return None
 if invoked_hook:
  ih=Path(invoked_hook);d=_read_recorded_external_hooks_dir(ih);j=_collect_hook_or_unwrap(ih)
  if j:return[],j
  if d is not None:a=False
  else:
   c=os.path.realpath(managed_git_hooks_dir())
   if os.path.realpath(ih.parent)!=c:a=False
 if a:
  e=wbconf.git_common_dir(repo)
  if e:
   g=_collect_hook_or_unwrap(Path(e)/"hooks"/"pre-push")
   if g:return[],g
 k:List[Path]=[];h:Set[str]=set()
 for i in candidates:
  if not i.is_file():continue
  f=os.path.realpath(i)
  if f==b or f in h:continue
  if _is_our_managed_hook(i):continue
  if not os.access(i,os.X_OK):continue
  h.add(f);k.append(i)
 return k,None
def discover_chained_pre_push_hooks(repo:str,invoked_hook:Optional[str]=None)->List[Path]:a,b=_verify_and_discover_chained_pre_push_hooks(repo,invoked_hook=invoked_hook);return a
def _invoke_chained_hook_preserving_basename(ch,hook_cli_args,stdin_bytes,repo,env):
 if ch.name=='pre-push':return subprocess.run([str(ch)]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=env).returncode
 e=str(ch.parent/'pre-push')
 try:
  with open(ch,'rb')as k:g=k.read(4096)
 except OSError:g=b''
 if g.startswith(b'\x7fELF'):return subprocess.run([e]+list(hook_cli_args),executable=str(ch),input=stdin_bytes,cwd=repo,env=env).returncode
 f=dict(env if env is not None else os.environ);f['WB_CHAINED_HOOK_PATH']=str(ch);j='__wb_s=$WB_CHAINED_HOOK_PATH; unset WB_CHAINED_HOOK_PATH; . "$__wb_s"'
 if not g.startswith(b'#!'):return subprocess.run(['/bin/sh','-c',j,e]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=f).returncode
 l=g.splitlines()[0][2:].decode('utf-8',errors='surrogateescape').strip();h=l.split(None,1);i=h[0]if h else '';c=h[1].strip()if len(h)>1 else '';d=os.path.basename(i);a=[i]+([c]if c else[])
 if d=='env' and c:
  b=shlex.split(c)if c=='-S' or c.startswith(('-S ','--split-string'))else c.split()
  while b and b[0]in('-S','--split-string'):b=b[1:]
  if b:d=os.path.basename(b[0]);a=[i,'-S',*b]if len(b)>1 else[i,b[0]]
 if d in('sh','dash','bash','zsh','ksh','ash'):return subprocess.run([*a,'-c',j,e]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=f).returncode
 if d=='python' or d.startswith('python3'):
  f['WB_CHAINED_HOOK_LOGICAL']=e
  m='def _wb():\n import multiprocessing.spawn as _mps,os,sys as _s;p=os.environ.pop("WB_CHAINED_HOOK_PATH");lp=os.environ.pop("WB_CHAINED_HOOK_LOGICAL",p);_s.argv=_s.argv[1:];rpp=os.environ.get("PYTHONPATH","");epp=bool(rpp)and("" in rpp.split(os.pathsep));pp={f(x)for x in rpp.split(os.pathsep)if x for f in(os.path.abspath,os.path.realpath)}|({"",os.getcwd(),os.path.abspath(os.getcwd()),os.path.realpath(os.getcwd())}if epp else set());cw={"",os.getcwd(),os.path.abspath(os.getcwd()),os.path.realpath(os.getcwd())}-pp;_s.path[:]=[x for x in _s.path if x not in cw];rp=os.path.realpath(p);getattr(_s.flags,"safe_path",0)or _s.path.insert(0,os.path.dirname(rp));_og=_mps.get_preparation_data\n def _gpd(n):\n  d=_og(n)\n  if d.get("init_main_from_path")==lp:d["init_main_from_path"]=rp\n  return d\n _mps.get_preparation_data=_gpd;_c=compile(open(rp,"rb").read(),lp,"exec");_d=_s.modules["__main__"].__dict__;_b=__builtins__;_ld=_d.get("__loader__");_d.clear();_d.update({"__name__":"__main__","__file__":lp,"__package__":None,"__spec__":None,"__loader__":_ld,"__cached__":None,"__builtins__":_b});return _c,_d\nexec(*_wb())'
  return subprocess.run([*a,'-c',m,e]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=f).returncode
 if d=='perl':n='my $p=delete $ENV{WB_CHAINED_HOOK_PATH}; $0=shift @ARGV; my $r=do $p; die $@ if $@; die $! unless defined $r;';return subprocess.run([*a,'-e',n,e]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=f).returncode
 return subprocess.run([str(ch)]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=env).returncode
def run_pre_push_with_chaining(repo:str,hook_cli_args:List[str],stdin_bytes:bytes,invoked_hook:Optional[str]=None,env:Optional[Dict[str,str]]=None,)->Tuple[int,List[str]]:
 b,a=evaluate_workbench_pre_push(repo,stdin_bytes,env=env)
 if b!=0:return b,a
 e,c=_verify_and_discover_chained_pre_push_hooks(repo,invoked_hook=invoked_hook)
 if c:a.append(c);return 1,a
 for ch in e:
  try:
   d=_invoke_chained_hook_preserving_basename(ch,hook_cli_args,stdin_bytes,repo,env)
   if d!=0:return d,a
  except OSError as exc:a.append(f"[wb-pre-push] Failed executing chained hook {ch}: {exc}");return 1,a
 return 0,a
