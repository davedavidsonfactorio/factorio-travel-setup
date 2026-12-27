from __future__ import annotations;import contextlib;import hashlib;import json;import os;import posixpath;import re;import shlex;import shutil;import stat;import subprocess;import sys;import tempfile;import threading;import time;from pathlib import Path;from typing import Any,Callable,Dict,List,Optional,Set,Tuple
try:import fcntl
except ImportError:fcntl=None
import wbconf;NL=chr(10);HOOK_MARKER="# factorio-workbench-managed-pre-push-v1";PASSTHROUGH_MARKER="# factorio-workbench-managed-passthrough-v1";ZERO_OID_RX=re.compile(r"^(?:0{40}|0{64})$");SHA256_LINE_RX=re.compile(r"^([0-9a-fA-F]{64})(?: [ *]|\s+)(.+)$");PROTECTED_REFS=("refs/heads/main","refs/heads/master","main","master");PASSTHROUGH_CLIENT_HOOKS=("applypatch-msg","pre-applypatch","post-applypatch","pre-commit","pre-merge-commit","prepare-commit-msg","commit-msg","post-commit","pre-rebase","post-checkout","post-merge","pre-receive","update","post-receive","post-update","reference-transaction","pre-auto-gc","post-rewrite","sendemail-validate","post-index-change",);SIGNATURE_SIDECAR_SUFFIXES=(".asc",".sig",".gpg",".pgp",".minisig",".ots",".pem",".crt",".cer",".der",".p7s",".cms",".pub",".dsse",".bundle",)
def is_manifest_filename(basename:str)->Optional[str]:
 _a=basename.lower()
 if _a.endswith(SIGNATURE_SIDECAR_SUFFIXES):return None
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
 segs=s.split("/")
 if any(seg in("",".","..")for seg in segs):return None
 return "/".join(segs)
def _no_replace_env()->Dict[str,str]:env=wbconf.scrub_git_context_env();env["GIT_NO_REPLACE_OBJECTS"]="1";return env
def resolve_worktree_toplevel(repo:str,timeout:float=5.0)->Optional[str]:
 try:
  r=subprocess.run(["git","--no-replace-objects","-C",repo,"rev-parse","--show-toplevel"],capture_output=True,text=True,env=_no_replace_env(),timeout=timeout,)
  if r.returncode==0 and r.stdout.strip():return os.path.realpath(r.stdout.strip())
 except(OSError,subprocess.SubprocessError):pass
 return None
def resolve_commit_oid(repo:str,rev:str="HEAD",timeout:float=5.0)->Optional[str]:
 clean_rev=(rev or "").strip()
 if not clean_rev or clean_rev.startswith("-"):return None
 try:
  r=subprocess.run(["git","--no-replace-objects","-C",repo,"rev-parse","--verify","--quiet","--end-of-options",f"{clean_rev}^{{commit}}"],capture_output=True,text=True,env=_no_replace_env(),timeout=timeout,)
  if r.returncode==0 and r.stdout.strip():return r.stdout.strip()
 except(OSError,subprocess.SubprocessError):pass
 return None
def resolve_tree_oid(repo:str,rev:str="HEAD",timeout:float=10.0)->Optional[str]:
 try:
  r=subprocess.run(["git","--no-replace-objects","-C",repo,"rev-parse","--verify","--quiet",f"{rev}^{{tree}}"],capture_output=True,text=True,env=_no_replace_env(),timeout=timeout,)
  if r.returncode==0 and r.stdout.strip():return r.stdout.strip()
 except(OSError,subprocess.SubprocessError):pass
 return None
def parse_ls_tree_rz(repo:str,rev:str,timeout:float=20.0,)->Optional[Dict[str,Tuple[str,str,str]]]:
 try:r=subprocess.run(["git","--no-replace-objects","-C",repo,"ls-tree","--full-tree","-rz",rev],capture_output=True,text=False,env=_no_replace_env(),timeout=timeout,)
 except(OSError,subprocess.SubprocessError):return None
 if r.returncode!=0:return None
 entries:Dict[str,Tuple[str,str,str]]={};raw=r.stdout or b""
 for rec in raw.split(b"\x00"):
  if not rec:continue
  _b=rec.find(b"\t")
  if _b<=0:continue
  _f=rec[:_b];_g=rec[_b+1:]
  try:_a=_f.decode("ascii",errors="strict").split(" ");_c=_g.decode("utf-8",errors="surrogateescape")
  except UnicodeDecodeError:continue
  if len(_a)!=3:continue
  _h,_d,_e=_a;entries[_c]=(_h,_d,_e)
 return entries
def _hash_blobs_streaming(repo:str,blob_oids:List[str],timeout:float=20.0,deadline_mono:Optional[float]=None,)->Optional[Dict[str,str]]:
 unique_oids=list(dict.fromkeys(oid for oid in blob_oids if oid))
 if not unique_oids:return{}
 eff_deadline=time.perf_counter()+max(0.01,timeout)
 if deadline_mono is not None:eff_deadline=min(eff_deadline,deadline_mono)
 rem_init=eff_deadline-time.perf_counter()
 if rem_init<=0.0:return None
 proc:Optional[subprocess.Popen]=None;watchdog:Optional[threading.Timer]=None;timed_out_flag=[False]
 try:
  proc=subprocess.Popen(["git","--no-replace-objects","-C",repo,"cat-file","--batch"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=_no_replace_env(),);assert proc.stdin is not None and proc.stdout is not None
  def _kill_on_deadline()->None:
   timed_out_flag[0]=True
   if proc is not None and proc.poll()is None:
    try:proc.kill()
    except OSError:pass
  watchdog=threading.Timer(max(0.01,eff_deadline-time.perf_counter()),_kill_on_deadline);watchdog.daemon=True;watchdog.start();digests:Dict[str,str]={}
  for req_oid in unique_oids:
   if timed_out_flag[0]or time.perf_counter()>=eff_deadline:proc.kill();return None
   proc.stdin.write((req_oid+NL).encode("ascii"));proc.stdin.flush();header_b=proc.stdout.readline()
   if not header_b or timed_out_flag[0]:return None
   hparts=header_b.decode("ascii",errors="replace").strip().split()
   if len(hparts)<3 or hparts[1]!="blob" or not hparts[2].isdigit():return None
   oid=hparts[0];rem=int(hparts[2]);h=hashlib.sha256()
   while rem>0:
    if timed_out_flag[0]or time.perf_counter()>=eff_deadline:proc.kill();return None
    chunk=proc.stdout.read(min(1024*1024,rem))
    if not chunk:return None
    h.update(chunk);rem-=len(chunk)
   proc.stdout.read(1);digests[oid]=h.hexdigest()
  proc.stdin.close();proc.stdin=None;rem_wait=max(0.01,eff_deadline-time.perf_counter());proc.wait(timeout=rem_wait);return digests if(not timed_out_flag[0]and proc.returncode==0)else None
 except(OSError,subprocess.SubprocessError):return None
 finally:
  if watchdog is not None:watchdog.cancel()
  if proc is not None and proc.poll()is None:
   try:proc.kill();proc.wait(timeout=1.0)
   except(OSError,subprocess.SubprocessError):pass
def _rem_timeout(default_cap:float,deadline_mono:Optional[float])->Optional[float]:
 if deadline_mono is None:return default_cap
 rem=deadline_mono-time.perf_counter()
 if rem<=0.0:return None
 return max(0.005,min(default_cap,rem))
MAX_MANIFEST_BLOB_BYTES=8*1024*1024;MAX_TOTAL_MANIFEST_BYTES=32*1024*1024
def _read_blobs_batched(repo:str,blob_oids:List[str],timeout:float=15.0,max_blob_bytes:int=MAX_MANIFEST_BLOB_BYTES,max_total_bytes:int=MAX_TOTAL_MANIFEST_BYTES,)->Optional[Dict[str,bytes]]:
 unique_oids=list(dict.fromkeys(oid for oid in blob_oids if oid))
 if not unique_oids:return{}
 eff_deadline=time.perf_counter()+max(0.05,timeout);proc:Optional[subprocess.Popen]=None;timed_out_flag=[False];watchdog:Optional[threading.Timer]=None
 try:
  proc=subprocess.Popen(["git","--no-replace-objects","-C",repo,"cat-file","--batch"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=_no_replace_env(),);assert proc.stdin is not None and proc.stdout is not None
  def _kill_on_deadline()->None:
   timed_out_flag[0]=True
   if proc is not None and proc.poll()is None:
    try:proc.kill()
    except OSError:pass
  watchdog=threading.Timer(max(0.05,eff_deadline-time.perf_counter()),_kill_on_deadline);watchdog.daemon=True;watchdog.start();out:Dict[str,bytes]={};total_read=0
  for req_oid in unique_oids:
   if timed_out_flag[0]or time.perf_counter()>=eff_deadline:proc.kill();return None
   proc.stdin.write((req_oid+NL).encode("ascii"));proc.stdin.flush();hdr=proc.stdout.readline()
   if not hdr:return None
   hparts=hdr.decode("ascii",errors="replace").strip().split()
   if len(hparts)<3 or hparts[1]!="blob" or not hparts[2].isdigit():return None
   oid=hparts[0];size=int(hparts[2])
   if size>max_blob_bytes or(total_read+size)>max_total_bytes:proc.kill();return None
   chunks:List[bytes]=[];rem=size
   while rem>0:
    if timed_out_flag[0]or time.perf_counter()>=eff_deadline:proc.kill();return None
    chunk=proc.stdout.read(min(1024*1024,rem))
    if not chunk:return None
    chunks.append(chunk);rem-=len(chunk)
   proc.stdout.read(1);out[oid]=b"".join(chunks);total_read+=size
  proc.stdin.close();proc.stdin=None;proc.wait(timeout=max(0.01,eff_deadline-time.perf_counter()));return out if(not timed_out_flag[0]and proc.returncode==0)else None
 except(OSError,subprocess.SubprocessError):return None
 finally:
  if watchdog is not None:watchdog.cancel()
  if proc is not None and proc.poll()is None:
   try:proc.kill();proc.wait(timeout=1.0)
   except(OSError,subprocess.SubprocessError):pass
def _check_regular_blob_entry(entries:Dict[str,Tuple[str,str,str]],target_path:str,context_label:str,errors:List[str])->Optional[str]:
 _b=entries.get(target_path)
 if _b is None:errors.append(f"{context_label}: referenced asset '{target_path}' is missing from committed tree (gitignored/untracked or staged-only)");return None
 mode,obj_type,_a=_b
 if mode=='120000':errors.append(f"{context_label}: referenced asset '{target_path}' is a symlink (mode 120000); regular committed blob (100644/100755) required");return None
 if mode=='160000' or obj_type=='commit':errors.append(f"{context_label}: referenced asset '{target_path}' is a gitlink/submodule (mode {mode}); regular committed blob (100644/100755) required");return None
 if mode not in('100644','100755')or obj_type!='blob':errors.append(f"{context_label}: referenced asset '{target_path}' has unsupported git mode/type ({mode} {obj_type}); regular committed blob required");return None
 return _a
def _sha256_file(path:str)->Optional[str]:
 h=hashlib.sha256()
 try:
  with open(path,"rb")as f:
   while True:
    _a=f.read(1024*1024)
    if not _a:break
    h.update(_a)
  return h.hexdigest()
 except OSError:return None
def verify_committed_tree_manifests(repo:str,rev:str="HEAD",verify_hashes:bool=False,check_disk_hashes:bool=False,timeout:float=20.0,deadline_mono:Optional[float]=None,)->Dict[str,Any]:
 ab=_rem_timeout(min(10.0,timeout),deadline_mono)
 if ab is None:return{"ok":False,"timed_out":True,"transient_error":True,"tree_oid":"","manifests_checked":0,"assets_checked":0,"hash_verified_assets":0,"path_only_assets":0,"errors":["deadline expired before resolving tree OID"],}
 tree_oid=resolve_tree_oid(repo,rev,timeout=ab)
 if not tree_oid:return{"ok":False,"timed_out":(deadline_mono is not None and time.perf_counter()>=deadline_mono),"transient_error":True,"tree_oid":"","manifests_checked":0,"assets_checked":0,"hash_verified_assets":0,"path_only_assets":0,"errors":[f"cannot resolve tree OID for {rev!r} in {repo}"],}
 af=_rem_timeout(timeout,deadline_mono)
 if af is None:return{"ok":False,"timed_out":True,"transient_error":True,"tree_oid":tree_oid,"manifests_checked":0,"assets_checked":0,"hash_verified_assets":0,"path_only_assets":0,"errors":["deadline expired before git ls-tree"],}
 _k=parse_ls_tree_rz(repo,tree_oid,timeout=af)
 if _k is None:return{"ok":False,"timed_out":(deadline_mono is not None and time.perf_counter()>=deadline_mono),"transient_error":True,"tree_oid":tree_oid,"manifests_checked":0,"assets_checked":0,"hash_verified_assets":0,"path_only_assets":0,"errors":[f"git ls-tree --full-tree -rz {tree_oid} failed in {repo}"],}
 _j=repo
 if check_disk_hashes:
  ac=_rem_timeout(min(5.0,timeout),deadline_mono)
  if ac is None:return{"ok":False,"timed_out":True,"transient_error":True,"tree_oid":tree_oid,"manifests_checked":0,"assets_checked":0,"hash_verified_assets":0,"path_only_assets":0,"errors":["deadline expired before resolving worktree toplevel"],}
  _j=resolve_worktree_toplevel(repo,timeout=ac)or repo
 errors:List[str]=[];_d=0;_f=0;_e=0;_a=0;manifest_candidates:List[Tuple[str,str,str,str,str]]=[];manifest_oids_to_read:List[str]=[]
 for tree_path,(mode,obj_type,manifest_oid)in sorted(_k.items()):
  ae=posixpath.basename(tree_path);_x=is_manifest_filename(ae)
  if _x is None:continue
  _d+=1
  if mode=="120000":errors.append(f"manifest '{tree_path}' is a symlink (mode 120000); regular committed blob required");continue
  if mode=="160000" or obj_type=="commit":errors.append(f"manifest '{tree_path}' is a gitlink/submodule (mode {mode}); regular committed blob required");continue
  if mode not in("100644","100755")or obj_type!="blob":errors.append(f"manifest '{tree_path}' has unsupported mode/type ({mode} {obj_type})");continue
  manifest_candidates.append((tree_path,ae,_x,manifest_oid,posixpath.dirname(tree_path)));manifest_oids_to_read.append(manifest_oid)
 manifest_blobs:Dict[str,bytes]={}
 if manifest_oids_to_read:
  ag=_rem_timeout(min(15.0,timeout),deadline_mono)
  if ag is None:return{"ok":False,"timed_out":True,"transient_error":True,"tree_oid":tree_oid,"manifests_checked":_d,"assets_checked":0,"hash_verified_assets":0,"path_only_assets":0,"errors":["deadline expired before reading manifest blobs"],}
  _y=_read_blobs_batched(repo,manifest_oids_to_read,timeout=ag)
  if _y is None:return{"ok":False,"timed_out":(deadline_mono is not None and time.perf_counter()>=deadline_mono),"transient_error":True,"tree_oid":tree_oid,"manifests_checked":_d,"assets_checked":0,"hash_verified_assets":0,"path_only_assets":0,"errors":[f"git cat-file --batch failed reading manifest blobs in {repo}"],}
  manifest_blobs=_y
 pending_hash_checks:List[Tuple[str,str,str,str]]=[]
 for tree_path,ae,_x,manifest_oid,manifest_dir in manifest_candidates:
  if deadline_mono is not None and time.perf_counter()>=deadline_mono:return{"ok":False,"timed_out":True,"transient_error":True,"tree_oid":tree_oid,"manifests_checked":_d,"assets_checked":_f,"hash_verified_assets":_e,"path_only_assets":_a,"errors":["deadline expired while parsing manifests"],}
  _u=manifest_blobs.get(manifest_oid)
  if _u is None:errors.append(f"cannot read committed manifest '{tree_path}' ({manifest_oid[:12]})");continue
  try:ai=_u.decode("utf-8")
  except UnicodeDecodeError as exc:errors.append(f"manifest '{tree_path}' is not valid UTF-8: {exc}");continue
  if _x=="sha256sums":
   for lineno,ad in enumerate(ai.splitlines(),1):
    line=ad.rstrip("\r")
    if not line.strip()or line.lstrip().startswith("#"):continue
    m=SHA256_LINE_RX.match(line)
    if not m:errors.append(f"{tree_path}:{lineno}: malformed SHA256SUMS line: {line[:120]!r}");continue
    expected_hex=m.group(1).lower();clean_rel=normalize_manifest_relpath(m.group(2))
    if not clean_rel:errors.append(f"{tree_path}:{lineno}: invalid or traversal asset path: {m.group(2)[:120]!r}");continue
    target_path=f"{manifest_dir}/{clean_rel}" if manifest_dir else clean_rel;_f+=1;ctx_lbl=f"{tree_path}:{lineno}";_g=_check_regular_blob_entry(_k,target_path,ctx_lbl,errors)
    if _g:
     if verify_hashes or check_disk_hashes:pending_hash_checks.append((ctx_lbl,target_path,_g,expected_hex))
     else:_a+=1
  elif _x=="json_manifest":
   if ae=="ARCHIVE_MANIFEST.json":
    aj,aa,_v=parse_archive_manifest_strict(ai,tree_path)
    if _v:errors.extend(_v);continue
    for slot_label,clean_rel,expected_sha,expected_exec in aa:
     target_path=f"{manifest_dir}/{clean_rel}" if manifest_dir else clean_rel;_f+=1;ctx_lbl=f"{tree_path} ({slot_label})";_g=_check_regular_blob_entry(_k,target_path,ctx_lbl,errors)
     if _g:
      if expected_exec is not None:
       c_mode=_k[target_path][0];_p=(c_mode=="100755")
       if _p!=expected_exec:errors.append(f"{ctx_lbl}: committed git mode {c_mode} for '{target_path}' does not match manifest executable={expected_exec}");continue
       if check_disk_hashes:
        _n=_j;_r=False
        for sg0 in target_path.split("/"):
         _n=os.path.join(_n,sg0)
         if os.path.islink(_n):_r=True;break
        df0=os.path.join(_j,*target_path.split("/"))
        if not _r and os.path.isfile(df0)and bool(os.lstat(df0).st_mode&0o111)!=expected_exec:errors.append(f"{ctx_lbl}: working-tree executable bit for '{target_path}' does not match manifest executable={expected_exec}");continue
      if verify_hashes or check_disk_hashes:pending_hash_checks.append((ctx_lbl,target_path,_g,expected_sha))
      else:_a+=1
    continue
   try:doc=json.loads(ai,object_pairs_hook=_no_dup_json_pairs)
   except ValueError as exc:errors.append(f"{tree_path}: invalid JSON: {exc}");continue
   if not isinstance(doc,dict):errors.append(f"{tree_path}: expected top-level JSON object");continue
   _l=False;raw_items:List[Tuple[str,Any]]=[]
   for key_name in("files","assets"):
    if key_name in doc:
     val=doc[key_name]
     if not isinstance(val,list):errors.append(f"{tree_path}: '{key_name}' must be a JSON array");_l=True;continue
     _l=True
     for idx,item in enumerate(val):raw_items.append((f"{key_name}[{idx}]",item))
   if not _l:errors.append(f"{tree_path}: JSON manifest must contain 'files' or 'assets' list");continue
   _h=False
   for slot_label,item in raw_items:
    expected_sha:Optional[str]=None;_m=False;expected_exec:Optional[bool]=None
    if isinstance(item,str):
     if _h:errors.append(f"{tree_path} ({slot_label}): ARCHIVE_MANIFEST.json entry must be an object with sha256");continue
     raw_rel=item
    elif isinstance(item,dict):
     raw_rel=item.get("path")if "path" in item else(item.get("file")if "file" in item else item.get("rel_path"))
     if "executable" in item:
      raw_ex=item["executable"]
      if not isinstance(raw_ex,bool):errors.append(f"{tree_path} ({slot_label}): malformed executable value {raw_ex!r} (expected JSON boolean)");continue
      expected_exec=raw_ex
     if "sha256" in item:
      _m=True;raw_sha=item["sha256"]
      if isinstance(raw_sha,str)and re.fullmatch(r"[0-9a-fA-F]{64}",raw_sha):expected_sha=raw_sha.lower()
      else:errors.append(f"{tree_path} ({slot_label}): malformed sha256 value {raw_sha!r} (expected 64 hex chars)");continue
    else:errors.append(f"{tree_path} ({slot_label}): invalid asset entry {item!r}");continue
    if _h and not _m:errors.append(f"{tree_path} ({slot_label}): ARCHIVE_MANIFEST.json asset entry missing required sha256");continue
    clean_rel=normalize_manifest_relpath(raw_rel)if isinstance(raw_rel,str)else None
    if not clean_rel:errors.append(f"{tree_path} ({slot_label}): invalid or traversal asset path {raw_rel!r}");continue
    target_path=f"{manifest_dir}/{clean_rel}" if manifest_dir else clean_rel
    if(not _h and manifest_dir and target_path not in _k and clean_rel.startswith(manifest_dir+"/")and clean_rel in _k):target_path=clean_rel
    _f+=1;ctx_lbl=f"{tree_path} ({slot_label})";_g=_check_regular_blob_entry(_k,target_path,ctx_lbl,errors)
    if _g:
     if expected_exec is not None:
      c_mode=_k[target_path][0];_p=(c_mode=="100755")
      if _p!=expected_exec:errors.append(f"{ctx_lbl}: committed git mode {c_mode} for '{target_path}' does not match manifest executable={expected_exec}");continue
      if check_disk_hashes:
       _n=_j;_r=False
       for sg0 in target_path.split("/"):
        _n=os.path.join(_n,sg0)
        if os.path.islink(_n):_r=True;break
       df0=os.path.join(_j,*target_path.split("/"))
       if not _r and os.path.isfile(df0)and bool(os.lstat(df0).st_mode&0o111)!=expected_exec:errors.append(f"{ctx_lbl}: working-tree executable bit for '{target_path}' does not match manifest executable={expected_exec}");continue
     if expected_sha and(verify_hashes or check_disk_hashes):pending_hash_checks.append((ctx_lbl,target_path,_g,expected_sha))
     elif check_disk_hashes:pending_hash_checks.append((ctx_lbl,target_path,_g,""))
     else:_a+=1
 asset_digests:Dict[str,str]={};_q=bool(pending_hash_checks and(verify_hashes or any(not e_hex for(_c,_t,_b,e_hex)in pending_hash_checks)))
 if _q:
  ah=_rem_timeout(timeout,deadline_mono)
  if ah is None:return{"ok":False,"timed_out":True,"transient_error":True,"tree_oid":tree_oid,"manifests_checked":_d,"assets_checked":_f,"hash_verified_assets":_e,"path_only_assets":_a,"errors":["deadline expired before verifying committed asset blob hashes"],}
  _z=_hash_blobs_streaming(repo,[b_oid for(_c,_t,b_oid,e_hex)in pending_hash_checks if(verify_hashes or not e_hex)],timeout=ah,deadline_mono=deadline_mono,)
  if _z is None:return{"ok":False,"timed_out":(deadline_mono is not None and time.perf_counter()>=deadline_mono),"transient_error":True,"tree_oid":tree_oid,"manifests_checked":_d,"assets_checked":_f,"hash_verified_assets":_e,"path_only_assets":_a,"errors":[f"streaming git cat-file --batch failed hashing referenced asset blobs in {repo}"],}
  asset_digests=_z
 for ctx_lbl,target_path,_g,expected_hex in pending_hash_checks:
  if deadline_mono is not None and time.perf_counter()>=deadline_mono:return{"ok":False,"timed_out":True,"transient_error":True,"tree_oid":tree_oid,"manifests_checked":_d,"assets_checked":_f,"hash_verified_assets":_e,"path_only_assets":_a,"errors":["deadline expired while hashing asset files"],}
  _i=True
  if expected_hex and verify_hashes:
   actual_hex=asset_digests.get(_g)
   if actual_hex is None:errors.append(f"{ctx_lbl}: failed reading committed blob '{target_path}'");_i=False
   elif actual_hex!=expected_hex:errors.append(f"{ctx_lbl}: committed blob SHA-256 mismatch for '{target_path}' " f"(expected {expected_hex[:12]}..., got {actual_hex[:12]}...)");_i=False
  if check_disk_hashes:
   ref_hex=expected_hex if expected_hex else(asset_digests.get(_g)or "");_s=_j;_o=False
   for seg in target_path.split("/"):
    _s=os.path.join(_s,seg)
    if os.path.islink(_s):_o=True;break
   _w=os.path.join(_j,*target_path.split("/"))
   if _o or not os.path.isfile(_w):errors.append(f"{ctx_lbl}: working-tree file missing or traverses a symlink: '{target_path}'");_i=False
   elif not ref_hex:errors.append(f"{ctx_lbl}: failed reading committed blob SHA-256 for '{target_path}'");_i=False
   else:
    disk_hex=_sha256_file(_w)
    if disk_hex!=ref_hex:errors.append(f"{ctx_lbl}: working-tree SHA-256 mismatch for '{target_path}' " f"(expected {ref_hex[:12]}..., got {(disk_hex or 'unreadable')[:12]}...)");_i=False
  if _i:
   if expected_hex:_e+=1
   else:_a+=1
 return{"ok":len(errors)==0,"timed_out":False,"transient_error":False,"tree_oid":tree_oid,"manifests_checked":_d,"assets_checked":_f,"hash_verified_assets":_e,"path_only_assets":_a,"errors":errors,}
def is_vault_common_dir(common_dir:str,cfg:Optional[Dict[str,Any]]=None)->bool:
 if isinstance(cfg,dict)and isinstance(cfg.get("vault_dir"),str)and cfg["vault_dir"].strip():_c=cfg["vault_dir"]
 else:_c=wbconf.trusted_vault_dir()
 _a=os.path.realpath(os.path.expanduser(str(_c)));_d=os.path.realpath(common_dir)
 if os.path.exists(os.path.join(_a,".git")):
  top=resolve_worktree_toplevel(_a)
  if top and os.path.realpath(top)==_a:
   _b=wbconf.git_common_dir(_a)
   if _b:return _d==os.path.realpath(_b)
 return False
def _is_ancestor(repo:str,anc_oid:str,desc_oid:str)->bool:
 if anc_oid==desc_oid:return True
 try:r=subprocess.run(["git","--no-replace-objects","-C",repo,"merge-base","--is-ancestor",anc_oid,desc_oid],capture_output=True,env=_no_replace_env(),timeout=5.0,);return r.returncode==0
 except(OSError,subprocess.SubprocessError):return False
def _review_covers_outgoing_push(repo:str,marker:Dict[str,Any],local_oid:str,remote_oid:str)->bool:
 _b=str(marker.get("base_oid")or "").strip();_a=str(marker.get("target_commit_oid")or "").strip()
 if not _b or not _a or _b==_a:return False
 if _a!=local_oid:return False
 if ZERO_OID_RX.match(remote_oid):return bool(ZERO_OID_RX.match(_b))
 return _b==remote_oid
def evaluate_workbench_pre_push(repo:str,stdin_bytes:bytes,env:Optional[Dict[str,str]]=None,cfg:Optional[Dict[str,Any]]=None,)->Tuple[int,List[str]]:
 _e=env if env is not None else os.environ;_f=cfg if cfg is not None else wbconf.load();protected_updates:List[Tuple[str,str,str]]=[]
 for _b in stdin_bytes.split(b"\n"):
  if _b.endswith(b"\r"):_b=_b[:-1]
  if not _b:continue
  parts=_b.split(b" ")
  if len(parts)!=4 or any(not p for p in parts):return 1,["[wb-pre-push] BLOCKED push: malformed pre-push stdin record (expected 4 ASCII-space-delimited fields)."]
  _i,_c,_g,_d=parts
  if(len(_c)not in(40,64)or len(_d)!=len(_c)or not re.fullmatch(rb"[0-9a-fA-F]+",_c)or not re.fullmatch(rb"[0-9a-fA-F]+",_d)):return 1,["[wb-pre-push] BLOCKED push: malformed commit OID in pre-push stdin record (expected matching 40- or 64-hex OIDs)."]
  local_oid=_c.decode("ascii").lower();remote_oid=_d.decode("ascii").lower();remote_ref=_g.decode("utf-8",errors="surrogateescape")
  if ZERO_OID_RX.match(local_oid):continue
  if remote_ref in PROTECTED_REFS:protected_updates.append((local_oid,remote_ref,remote_oid))
 if not protected_updates:return 0,[]
 _a=wbconf.git_common_dir(repo)
 if not _a:return 1,[f"[wb-pre-push] BLOCKED protected push in {repo}: failed to resolve git_common_dir (fail-closed)."]
 if is_vault_common_dir(_a,cfg):return 0,[]
 ttl_min=float(_f.get("review_ttl_minutes")or 45.0);review_skip=str(_e.get("REVIEW_SKIP")or "").strip();messages:List[str]=[];errors:List[str]=[]
 for local_oid,remote_ref,remote_oid in protected_updates:
  tree_oid=resolve_tree_oid(repo,local_oid)
  if not tree_oid:errors.append(f"[wb-pre-push] Cannot resolve tree OID for outgoing commit {local_oid[:12]} -> {remote_ref}.");continue
  if review_skip:messages.append(f"[wb-pre-push] REVIEW_SKIP={review_skip!r}: bypassing code-review check for {local_oid[:12]} -> {remote_ref} " "(committed asset manifest verification still enforced).")
  else:
   sug_range=f"EMPTY..{local_oid[:12]}" if ZERO_OID_RX.match(remote_oid)else f"{remote_oid[:12]}..{local_oid[:12]}";marker=wbconf.load_authorizing_code_review(_a,tree_oid,ttl_minutes=ttl_min)
   if marker is None:errors.append(f"[wb-pre-push] BLOCKED push of {local_oid[:12]} (tree {tree_oid[:12]}) -> {remote_ref}: " f"no fresh authorizing `cross-review --kind code` marker found within {int(ttl_min)}m.\n" f"  Run: cross-review --kind code --goal '...' --repo . --diff {sug_range}\n" f"  (Or prefix trivial one-line/offline pushes with REVIEW_SKIP='<reason>'.)")
   elif not _review_covers_outgoing_push(repo,marker,local_oid,remote_oid):errors.append(f"[wb-pre-push] BLOCKED push of {local_oid[:12]} -> {remote_ref}: " f"recorded review base {str(marker.get('base_oid',''))[:12]} does not cover remote tip {remote_oid[:12]}.\n" f"  Re-run against the full outgoing range: cross-review --kind code --goal '...' --repo . --diff {sug_range}")
  _h=verify_committed_tree_manifests(repo,rev=local_oid,verify_hashes=True,check_disk_hashes=False)
  if not _h["ok"]:
   errors.append(f"[wb-pre-push] BLOCKED push of {local_oid[:12]} -> {remote_ref}: " "committed-tree asset manifest integrity failed (NEVER bypassed by REVIEW_SKIP):")
   for err in _h["errors"]:errors.append(f"  - {err}")
 if errors:return 1,messages+errors
 return 0,messages
_UNSET=object()
def _no_dup_json_pairs(pairs:List[Tuple[str,Any]])->Dict[str,Any]:
 obj:Dict[str,Any]={}
 for k_p,v_p in pairs:
  if k_p in obj:raise ValueError(f"duplicate JSON key {k_p!r}")
  obj[k_p]=v_p
 return obj
def parse_archive_manifest_strict(text:str,ctx_label:str="ARCHIVE_MANIFEST.json")->Tuple[Optional[Dict[str,Any]],List[Tuple[str,str,str,Optional[bool]]],List[str]]:
 errs:List[str]=[]
 try:doc=json.loads(text,object_pairs_hook=_no_dup_json_pairs)
 except ValueError as exc:return None,[],[f"{ctx_label}: invalid JSON: {exc}"]
 if not isinstance(doc,dict):return None,[],[f"{ctx_label}: expected top-level JSON object"]
 if "files" in doc and not isinstance(doc["files"],list):errs.append(f"{ctx_label}: 'files' must be a JSON array")
 assets=doc.get("assets")
 if not isinstance(assets,list)or len(assets)==0:errs.append(f"{ctx_label}: ARCHIVE_MANIFEST.json must contain a non-empty 'assets' array with sha256 digests");return None,[],errs
 if "files" in doc and isinstance(doc["files"],list):
  norm_files=[normalize_manifest_relpath(x)if isinstance(x,str)else None for x in doc["files"]];_c=[normalize_manifest_relpath(a.get("path")if isinstance(a,dict)and isinstance(a.get("path"),str)else "")for a in assets]
  if any(nf is None for nf in norm_files)or norm_files!=_c:return None,[],[f"{ctx_label}: ARCHIVE_MANIFEST.json 'files' list does not match 'assets' paths"]
 parsed_items:List[Tuple[str,str,str,Optional[bool]]]=[]
 for idx,_a in enumerate(assets):
  slot=f"assets[{idx}]"
  if not isinstance(_a,dict):errs.append(f"{ctx_label} ({slot}): ARCHIVE_MANIFEST.json entry must be an object with sha256");continue
  raw_rel=_a.get("path")if "path" in _a else(_a.get("file")if "file" in _a else _a.get("rel_path"));expected_exec:Optional[bool]=None
  if "executable" in _a:
   raw_ex=_a["executable"]
   if not isinstance(raw_ex,bool):errs.append(f"{ctx_label} ({slot}): malformed executable value {raw_ex!r} (expected JSON boolean)");continue
   expected_exec=raw_ex
  if "sha256" not in _a:errs.append(f"{ctx_label} ({slot}): ARCHIVE_MANIFEST.json asset entry missing required sha256");continue
  raw_sha=_a["sha256"]
  if not(isinstance(raw_sha,str)and re.fullmatch(r"[0-9a-fA-F]{64}",raw_sha)):errs.append(f"{ctx_label} ({slot}): malformed sha256 value {raw_sha!r} (expected 64 hex chars)");continue
  _b=normalize_manifest_relpath(raw_rel)if isinstance(raw_rel,str)else None
  if not _b:errs.append(f"{ctx_label} ({slot}): invalid or traversal asset path {raw_rel!r}");continue
  parsed_items.append((slot,_b,raw_sha.lower(),expected_exec))
 return(doc if not errs else None),parsed_items,errs
NON_PASSTHROUGH_SPECIAL_HOOKS=("push-to-checkout","proc-receive","fsmonitor-watchman")
def _reject_control_chars_in_hook_spec(val:str,field_name:str)->None:
 if any(ch in val for ch in("\r","\n","\x00")):raise ValueError(f"refused CR/LF/NUL control character in {field_name}")
def _parse_local_git_config_hooks_path(config_file:str)->Tuple[Optional[str],bool]:
 if not os.path.isfile(config_file):return None,False
 sec="";_a=False;found:Optional[str]=None
 try:
  with open(config_file,encoding="utf-8",errors="replace")as f:
   for _b in f:
    s=_b.strip()
    if not s or s.startswith(("#",";")):continue
    if s.startswith("[")and "]" in s:
     sec=s[1:s.index("]")].strip().lower()
     if sec=="include" or sec.startswith("includeif ")or sec.startswith('includeif"'):_a=True
     continue
    if "=" in s:
     k,v=s.split("=",1);kl=k.strip().lower();val=v.strip()
     if len(val)>=2 and val[0]=='"' and val[-1]=='"':val=val[1:-1].replace('\\"','"').replace("\\\\","\\")
     if sec=="core" and kl=="hookspath":found=val
     elif sec=="extensions" and kl=="worktreeconfig" and val.lower()in("true","1","yes","on"):_a=True
 except OSError:return None,True
 return found,_a
def inspect_repo_local_hooks_fast(repo:str|Path,common_dir:Optional[str]=None,timeout:float=0.25,)->Dict[str,Any]:
 rp=os.path.abspath(os.path.expanduser(str(repo)));cd=common_dir or wbconf.git_common_dir(rp)
 if not cd:return{"indeterminate":os.path.lexists(os.path.join(rp,".git")),"ungated_hooks_dir":"","shadowed_special_hooks":[]}
 _e=os.path.realpath(cd);_a=Path(_e)/"hooks";_b,_c=_parse_local_git_config_hooks_path(os.path.join(_e,"config"))
 if _c:
  if timeout<=0:return{"indeterminate":True,"ungated_hooks_dir":"","shadowed_special_hooks":[]}
  _f={k:v for k,v in _no_replace_env().items()if k not in wbconf._GIT_CONTEXT_ENV_KEYS}
  try:
   r=subprocess.run(["git","-C",rp,"config","--includes","--path","--get","core.hooksPath"],capture_output=True,text=True,env=_f,timeout=timeout,)
   if r.returncode==0:_b=r.stdout.strip()or None
   elif r.returncode==1 and not(r.stderr or "").strip():_b=None
   else:return{"indeterminate":True,"ungated_hooks_dir":"","shadowed_special_hooks":[]}
  except(OSError,subprocess.SubprocessError):return{"indeterminate":True,"ungated_hooks_dir":"","shadowed_special_hooks":[]}
 if _b:
  _g=Path(os.path.expanduser(_b))
  if not _g.is_absolute():_g=Path(rp)/_g
  _h="" if _is_active_managed_pre_push(_g/"pre-push")else str(_g);shadowed:List[str]=[]
  if os.path.realpath(_g)!=os.path.realpath(_a):
   for _d in NON_PASSTHROUGH_SPECIAL_HOOKS:
    hp=_a/_d
    if hp.is_file()and os.access(hp,os.X_OK):shadowed.append(_d)
  return{"indeterminate":False,"ungated_hooks_dir":_h,"shadowed_special_hooks":shadowed}
 shadowed=[]
 for _d in NON_PASSTHROUGH_SPECIAL_HOOKS:
  hp=_a/_d
  if hp.is_file()and os.access(hp,os.X_OK):shadowed.append(_d)
 return{"indeterminate":False,"ungated_hooks_dir":"","shadowed_special_hooks":shadowed}
def find_shadowed_special_local_hooks(repo:str|Path)->List[str]:return list(inspect_repo_local_hooks_fast(repo).get("shadowed_special_hooks")or[])
_HOOKS_DIR_LOCKS_GUARD=threading.Lock();_HOOKS_DIR_PROCESS_LOCKS:Dict[str,threading.RLock]={};_HOOKS_DIR_LOCAL=threading.local()
@contextlib.contextmanager
def _hold_hooks_dir_lock(hooks_dir:Path):
 real_hd=os.path.realpath(str(hooks_dir))
 with _HOOKS_DIR_LOCKS_GUARD:
  rlock=_HOOKS_DIR_PROCESS_LOCKS.get(real_hd)
  if rlock is None:rlock=threading.RLock();_HOOKS_DIR_PROCESS_LOCKS[real_hd]=rlock
 held_depths:Dict[str,int]=getattr(_HOOKS_DIR_LOCAL,"depths",None)
 if held_depths is None:held_depths={};_HOOKS_DIR_LOCAL.depths=held_depths
 with rlock:
  depth=held_depths.get(real_hd,0)
  if depth>0:
   held_depths[real_hd]=depth+1
   try:yield
   finally:held_depths[real_hd]=depth
   return
  locks_root=Path(wbconf.state_dir("git-hooks"))/"dir-locks";locks_root.mkdir(parents=True,exist_ok=True);digest=hashlib.sha256(real_hd.encode("utf-8",errors="surrogateescape")).hexdigest()[:32];lock_file=locks_root/f"{digest}.lock";fd=os.open(str(lock_file),os.O_RDWR|os.O_CREAT|getattr(os,"O_NOFOLLOW",0),0o600);held_depths[real_hd]=1
  try:
   if fcntl is not None:fcntl.flock(fd,fcntl.LOCK_EX)
   yield
  finally:
   held_depths.pop(real_hd,None)
   if fcntl is not None:
    try:fcntl.flock(fd,fcntl.LOCK_UN)
    except OSError:pass
   try:os.close(fd)
   except OSError:pass
def _create_backup_noreplace(src_name:str,dst_name:str,dir_fd:Optional[int]=None,hooks_dir:Optional[Path]=None,)->None:
 try:
  if dir_fd is not None:os.link(src_name,dst_name,src_dir_fd=dir_fd,dst_dir_fd=dir_fd,follow_symlinks=False)
  else:assert hooks_dir is not None;os.link(str(hooks_dir/src_name),str(hooks_dir/dst_name),follow_symlinks=False)
  return
 except FileExistsError:raise
 except OSError:
  import ctypes as _ctypes;import platform as _platform
  if _platform.system()=="Linux":
   _c=_platform.machine();_a=316 if _c in("x86_64","amd64")else(276 if _c in("aarch64","arm64")else 0)
   if _a:
    _f=_ctypes.CDLL(None,use_errno=True);_ctypes.set_errno(0);dfd=_ctypes.c_int(dir_fd if dir_fd is not None else-100);_d=src_name if dir_fd is not None else str(hooks_dir/src_name);_e=dst_name if dir_fd is not None else str(hooks_dir/dst_name);rc=_f.syscall(_ctypes.c_long(_a),dfd,_ctypes.c_char_p(os.fsencode(_d)),dfd,_ctypes.c_char_p(os.fsencode(_e)),_ctypes.c_uint(1),)
    if rc==0:return
    _b=_ctypes.get_errno()or 17;raise OSError(_b,os.strerror(_b))
  raise
def _is_valid_chained_backup_name(name:str)->bool:
 if name=="pre-push.wb-chained":return True
 if name.startswith("pre-push.wb-chained."):suf=name[len("pre-push.wb-chained."):];return bool(suf.isdigit()and not suf.startswith("0")and int(suf)>=2)
 return False
_REPO_HOOKS_RLOCK=threading.RLock();_REPO_HOOKS_LOCAL=threading.local()
def _repo_hooks_registry_path()->Path:return Path(wbconf.state_dir("git-hooks"))/"repo-installs.json"
@contextlib.contextmanager
def _hold_repo_hooks_lock():
 with _REPO_HOOKS_RLOCK:
  depth=int(getattr(_REPO_HOOKS_LOCAL,"depth",0)or 0)
  if depth>0:
   _REPO_HOOKS_LOCAL.depth=depth+1
   try:yield
   finally:_REPO_HOOKS_LOCAL.depth=depth
   return
  lock_path=Path(wbconf.state_dir("git-hooks"))/".repo-installs.lock";fd=os.open(str(lock_path),os.O_RDWR|os.O_CREAT|getattr(os,"O_NOFOLLOW",0),0o600);_REPO_HOOKS_LOCAL.depth=1
  try:
   if fcntl is not None:fcntl.flock(fd,fcntl.LOCK_EX)
   yield
  finally:
   _REPO_HOOKS_LOCAL.depth=0
   if fcntl is not None:
    try:fcntl.flock(fd,fcntl.LOCK_UN)
    except OSError:pass
   os.close(fd)
def _canonical_repo_and_git_dir(repo_or_git_dir:str|Path)->Tuple[str,str]:
 _a=os.path.realpath(str(repo_or_git_dir));_d=wbconf.git_common_dir(_a)
 if _d:_b=os.path.realpath(_d);_c=os.path.dirname(_b)if os.path.basename(_b)==".git" else _b;return _c,_b
 if os.path.isfile(os.path.join(_a,"HEAD"))and os.path.isdir(os.path.join(_a,"objects")):_c=os.path.dirname(_a)if os.path.basename(_a)==".git" else _a;return _c,_a
 return _a,""
def _load_repo_hooks_registry_strict(reg_p:Path)->List[Dict[str,str]]:
 if reg_p.is_symlink():raise RuntimeError(f"refused symlinked tracked repo hook registry: {reg_p}")
 if not reg_p.exists():return[]
 try:
  doc=json.loads(reg_p.read_text(encoding="utf-8"))
  if not isinstance(doc,list):raise ValueError("registry root must be a JSON list")
  entries:List[Dict[str,str]]=[]
  for e in doc:
   if not isinstance(e,dict)or not isinstance(e.get("hooks_dir"),str)or not e["hooks_dir"]:raise ValueError("invalid registry entry")
   if not(isinstance(e.get("repo"),str)and e["repo"])and not(isinstance(e.get("git_dir"),str)and e["git_dir"]):raise ValueError("registry entry missing repo/git_dir")
   item:Dict[str,str]={"repo":str(e.get("repo")or e.get("git_dir")),"hooks_dir":str(e["hooks_dir"]),}
   if isinstance(e.get("git_dir"),str)and e["git_dir"]:item["git_dir"]=str(e["git_dir"])
   if isinstance(e.get("worktree_git_dir"),str)and e["worktree_git_dir"]:item["worktree_git_dir"]=str(e["worktree_git_dir"])
   if isinstance(e.get("chained_backup"),str)and e["chained_backup"]:item["chained_backup"]=str(e["chained_backup"])
   entries.append(item)
  return entries
 except(OSError,ValueError)as exc:raise RuntimeError(f"corrupted or unreadable tracked repo hook registry {reg_p}: {exc}")from exc
def record_repo_hook_install(repo:str|Path,hooks_dir:Path,chained_backup:str="none",worktree_git_dir:str="",)->None:
 _f=chained_backup if chained_backup else "none";_b=os.path.realpath(worktree_git_dir)if worktree_git_dir else ""
 with _hold_repo_hooks_lock():
  _j=_repo_hooks_registry_path();_c=_load_repo_hooks_registry_strict(_j);_g,_d=_canonical_repo_and_git_dir(repo);_h=os.path.realpath(str(hooks_dir));_k=_b or _d or _g;_i=False
  for _a in _c:
   _l=_a.get("worktree_git_dir")or _a.get("git_dir")or _a.get("repo")
   if _l==_k and _a.get("hooks_dir")==_h:
    _e=False
    if _a.get("chained_backup")!=_f:_a["chained_backup"]=_f;_e=True
    if _b and _a.get("worktree_git_dir")!=_b:_a["worktree_git_dir"]=_b;_e=True
    if _e:wbconf.atomic_write_json(_j,_c,fsync_parent=True)
    _i=True;break
  if not _i:
   new_e:Dict[str,str]={"repo":_g,"hooks_dir":_h,"chained_backup":_f}
   if _d:new_e["git_dir"]=_d
   if _b:new_e["worktree_git_dir"]=_b
   _c.append(new_e);wbconf.atomic_write_json(_j,_c,fsync_parent=True)
def _unrecord_repo_hook_install_unlocked(repo:str|Path,hooks_dir:Path,worktree_git_dir:str="")->None:
 _a=_repo_hooks_registry_path()
 if not _a.exists()and not _a.is_symlink():return
 entries=_load_repo_hooks_registry_strict(_a);rp_real,gd_real=_canonical_repo_and_git_dir(repo);hd_real=os.path.realpath(str(hooks_dir));wt_gd_real=os.path.realpath(worktree_git_dir)if worktree_git_dir else ""
 if wt_gd_real:_b=[e for e in entries if not((e.get("worktree_git_dir")or "")==wt_gd_real and e.get("hooks_dir")==hd_real)]
 else:match_keys={k for k in(rp_real,gd_real,os.path.realpath(str(repo)))if k};_b=[e for e in entries if not(not e.get("worktree_git_dir")and((e.get("git_dir")or "")in match_keys or(e.get("repo")or "")in match_keys)and e.get("hooks_dir")==hd_real)]
 wbconf.atomic_write_json(_a,_b,fsync_parent=True)
def _unrecord_repo_hook_install(repo:str|Path,hooks_dir:Path,_locked:bool=False,worktree_git_dir:str="")->None:
 if _locked:_unrecord_repo_hook_install_unlocked(repo,hooks_dir,worktree_git_dir=worktree_git_dir)
 else:
  with _hold_repo_hooks_lock():_unrecord_repo_hook_install_unlocked(repo,hooks_dir,worktree_git_dir=worktree_git_dir)
def _git_config_get_strict(cmd:List[str],env:Dict[str,str])->str:
 try:r=subprocess.run(cmd,capture_output=True,text=True,env=env,timeout=5)
 except(OSError,subprocess.SubprocessError)as exc:raise RuntimeError(f"{' '.join(cmd)} failed: {exc}")from exc
 if r.returncode==0:return r.stdout.strip()
 if r.returncode==1 and not(r.stderr or "").strip():return ""
 raise RuntimeError(f"{' '.join(cmd)} failed (exit {r.returncode}): {(r.stderr or r.stdout).strip()}")
def uninstall_tracked_repo_hooks(cfg:Optional[Dict[str,Any]]=None)->None:
 with _hold_repo_hooks_lock():
  reg_p=_repo_hooks_registry_path();reg_entries=_load_repo_hooks_registry_strict(reg_p);candidates:List[Tuple[str,str,Path,bool,Dict[str,str]]]=[]
  for e in reg_entries:
   rp_s=str(e.get("repo")or "");gd_s=str(e.get("git_dir")or "");hd_p=Path(str(e["hooks_dir"]))
   if not gd_s and hd_p.name=="hooks" and(hd_p.parent/"HEAD").is_file():gd_s=str(hd_p.parent)
   candidates.append((rp_s,gd_s,hd_p,True,e))
  loaded=cfg if cfg is not None else wbconf.load();code_root=Path(os.path.expanduser(str(loaded.get("code_dir")or "~/code")))
  if code_root.is_dir()and not code_root.is_symlink():
   for child in sorted(code_root.iterdir()):
    if child.is_dir()and not child.is_symlink()and(child/".git").is_dir()and not(child/".git").is_symlink():
     gd_path=(child/".git").resolve();gd_c=str(gd_path)
     for admin_sub in("hooks","wb-hooks"):
      ch_hooks=gd_path/admin_sub
      if not ch_hooks.is_symlink()and(_is_our_managed_hook(ch_hooks/"pre-push")or(ch_hooks/".wb-preserved-hookspath.json").is_file()):candidates.append((str(child),gd_c,ch_hooks,False,{}))
     wt_root=gd_path/"worktrees"
     if wt_root.is_dir()and not wt_root.is_symlink():
      for wt_adm in sorted(wt_root.iterdir()):
       if wt_adm.is_dir()and not wt_adm.is_symlink():
        wt_wbh=wt_adm/"wb-hooks"
        if not wt_wbh.is_symlink()and(_is_our_managed_hook(wt_wbh/"pre-push")or(wt_wbh/".wb-preserved-hookspath.json").is_file()):candidates.append((str(child),gd_c,wt_wbh,False,{"worktree_git_dir":str(wt_adm.resolve())}))
  def _build_complete_registry_record(rp_s:str,gd_s:str,hd_p:Path,wt_gd_s:str,raw_e:Dict[str,str])->Dict[str,str]:
   rec:Dict[str,str]={"repo":os.path.realpath(rp_s or gd_s or wt_gd_s),"hooks_dir":os.path.realpath(str(hd_p)),"chained_backup":str(raw_e.get("chained_backup")or "none"),}
   if gd_s:rec["git_dir"]=os.path.realpath(gd_s)
   if wt_gd_s:rec["worktree_git_dir"]=os.path.realpath(wt_gd_s)
   return rec
  seen:Set[Tuple[str,str]]=set();failures:List[str]=[];failed_entries:List[Dict[str,str]]=[]
  for rp,gd,hd,from_reg,raw_entry in candidates:
   wt_gd_e=str(raw_entry.get("worktree_git_dir")or "");target=wt_gd_e if(wt_gd_e and os.path.isdir(wt_gd_e))else(gd if(gd and os.path.isdir(gd))else rp);key=(os.path.abspath(wt_gd_e or target or rp),os.path.abspath(str(hd)))
   if key in seen:continue
   seen.add(key)
   if wt_gd_e and not os.path.exists(wt_gd_e):
    if gd and os.path.isdir(gd)and(Path(gd)/"HEAD").is_file():
     if hd.is_dir():
      try:
       gd_real_m=os.path.realpath(gd);wt_real_m=os.path.realpath(wt_gd_e);is_admin_m=_is_git_admin_managed_hooks_dir(gd_real_m,hd,wt_git_dir=wt_real_m);shared_other_m=False
       if not is_admin_m and reg_p.is_file()and not reg_p.is_symlink():
        hd_real_m=os.path.realpath(hd)
        for e_m in _load_repo_hooks_registry_strict(reg_p):
         if e_m.get("hooks_dir")!=hd_real_m:continue
         other_m_key=e_m.get("worktree_git_dir")or e_m.get("git_dir")or e_m.get("repo")or ""
         if other_m_key and other_m_key!=wt_real_m:shared_other_m=True;break
       if not shared_other_m:uninstall_pre_push_hook_at(hd,recorded_chained=raw_entry.get("chained_backup"))
       _unrecord_repo_hook_install_unlocked(rp or gd,hd,worktree_git_dir=wt_gd_e)
      except(OSError,RuntimeError)as exc:failures.append(f"{wt_gd_e}: {exc}");failed_entries.append(_build_complete_registry_record(rp,gd,hd,wt_gd_e,raw_entry))
     continue
    if from_reg:failures.append(f"{wt_gd_e}: tracked worktree repository unavailable ({gd})");failed_entries.append(_build_complete_registry_record(rp,gd,hd,wt_gd_e,raw_entry))
    continue
   if not target or not os.path.isdir(target)or not hd.is_dir():
    if from_reg:failures.append(f"{wt_gd_e or rp or gd}: tracked repository or hooks directory unavailable ({hd})");failed_entries.append(_build_complete_registry_record(rp,gd,hd,wt_gd_e,raw_entry))
    continue
   try:rec_cb_e=raw_entry.get("chained_backup")if from_reg else None;uninstall_repo_pre_push_hook(target,hd,dry=False,_registry_locked=True,recorded_chained=rec_cb_e,worktree_git_dir=wt_gd_e,)
   except RuntimeError as exc:failures.append(f"{target}: {exc}");failed_entries.append(_build_complete_registry_record(rp or target,gd,hd,wt_gd_e,raw_entry))
  if failed_entries:wbconf.atomic_write_json(reg_p,failed_entries,fsync_parent=True)
  elif reg_p.is_file():reg_p.unlink(missing_ok=True)
  if failures:raise RuntimeError("failed restoring repository Git hooks: "+"; ".join(failures))
def _external_dir_passthrough_script(ext_hooks_spec:str,hook_name:str)->str:
 _reject_control_chars_in_hook_spec(ext_hooks_spec,"external hooks directory");_reject_control_chars_in_hook_spec(hook_name,"hook name");exp_spec=os.path.expanduser(ext_hooks_spec)
 if os.path.isabs(exp_spec):_a=f"ext_hook={shlex.quote(os.path.join(exp_spec,hook_name))}"
 else:rel_target=shlex.quote(os.path.join(ext_hooks_spec,hook_name));_a=NL.join(['top=$(git rev-parse --show-toplevel 2>/dev/null || pwd)',f'ext_hook="$top"/{rel_target}',])
 out=NL.join(["#!/bin/sh",PASSTHROUGH_MARKER,_a,'if [ -f "$ext_hook" ] && [ -x "$ext_hook" ] && [ "$ext_hook" != "$0" ]; then','  exec "$ext_hook" "$@"','fi','exit 0',"",])
 if len(out.encode("utf-8",errors="surrogateescape"))>4096:raise ValueError("generated external hooks passthrough script exceeds 4096-byte budget")
 return out
def _resolve_repo_worktree_gitdir(rp:str,clean_env:Dict[str,str])->str:
 try:
  _b=subprocess.run(["git","-C",rp,"rev-parse","--git-dir"],capture_output=True,text=True,env=clean_env,timeout=5,)
  if _b.returncode==0 and _b.stdout.strip():_a=_b.stdout.strip();return os.path.realpath(_a if os.path.isabs(_a)else os.path.join(rp,_a))
 except(OSError,subprocess.SubprocessError):pass
 return ""
def _read_entry_at_dirfd(dir_fd:int,name:str)->Tuple[str,Any]:
 try:st=os.stat(name,dir_fd=dir_fd,follow_symlinks=False)
 except FileNotFoundError:return("absent",None)
 if stat.S_ISLNK(st.st_mode):return("symlink",os.readlink(name,dir_fd=dir_fd))
 if stat.S_ISDIR(st.st_mode):return("dir",None)
 if stat.S_ISREG(st.st_mode):
  ffd=os.open(name,os.O_RDONLY|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_NONBLOCK",0),dir_fd=dir_fd)
  try:
   fst=os.fstat(ffd)
   if not stat.S_ISREG(fst.st_mode):raise OSError(f"non-regular entry {name!r}")
   with os.fdopen(ffd,"rb")as rf:return("file",(rf.read(),fst.st_mode&0o7777))
  except BaseException:
   try:os.close(ffd)
   except OSError:pass
   raise
 return("other",None)
def _atomic_write_at_dirfd(dir_fd:int,name:str,data:bytes,mode:int,check_sim_fail:bool=False,)->None:
 _b=f".{name}.{os.getpid()}.{time.monotonic_ns()}.tmp";_c=os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0);tfd=os.open(_b,_c,0o600,dir_fd=dir_fd);_a=False
 try:
  try:os.fchmod(tfd,0o600);wbconf.write_all_bytes(tfd,data);os.fsync(tfd);os.fchmod(tfd,mode)
  finally:os.close(tfd)
  if check_sim_fail and os.environ.get("WB_SIMULATE_HOOK_WRITE_FAIL")=="1":raise OSError("Simulated pre-push wrapper staging failure")
  os.replace(_b,name,src_dir_fd=dir_fd,dst_dir_fd=dir_fd);_a=True
 finally:
  if not _a:
   try:os.unlink(_b,dir_fd=dir_fd)
   except OSError:pass
def _is_valid_managed_hook_text(text:str)->bool:
 _f=text.replace("\r\n","\n")
 if len(_f.encode("utf-8",errors="surrogateescape"))>4096 or not _f.endswith("\n"):return False
 lns=_f.split("\n")
 if len(lns)<4 or lns[0]!="#!/bin/sh" or lns[-1]!="":return False
 if lns[1]==HOOK_MARKER:
  if len(lns)not in(4,5,6,7,8,9):return False
  _p=lns[-2]
  try:_m=shlex.split(_p)
  except ValueError:return False
  if len(_m)not in(4,7)or _m[0]!="exec":return False
  exe_p=_m[1]
  if any(c in exe_p for c in("\r","\n","\x00")):return False
  if not os.path.isabs(exe_p)or os.path.basename(exe_p)!="wb-git-pre-push":return False
  if len(_m)==4:
   if _m[2:]!=["run","$@"]:return False
   _c=NL.join(["#!/bin/sh",HOOK_MARKER,f'exec {shlex.quote(exe_p)} run "$@"',""]);return _f==_c
  if _m[2:]!=["run","--invoked-hook","$0","--","$@"]:return False
  cb_val:Optional[str]=None;ce_val:Optional[bool]=None;ck_val:Optional[str]=None;ct_val:str="";_d=""
  for hdr in lns[2:-2]:
   if hdr.startswith("# wb-chained-backup: ")and cb_val is None:
    _e=hdr[len("# wb-chained-backup: "):]
    if _e!="none" and not _is_valid_chained_backup_name(_e):return False
    cb_val=_e
   elif hdr.startswith("# wb-chained-exec: ")and ce_val is None:
    _g=hdr[len("# wb-chained-exec: "):]
    if _g not in("0","1")or cb_val in(None,"none"):return False
    ce_val=(_g=="1")
   elif hdr.startswith("# wb-chained-kind: ")and ck_val is None:
    _h=hdr[len("# wb-chained-kind: "):]
    if _h not in("file","symlink")or cb_val in(None,"none"):return False
    ck_val=_h
   elif hdr.startswith("# wb-chained-target-hex: ")and not ct_val:
    _a=hdr[len("# wb-chained-target-hex: "):]
    if ck_val!="symlink" or not _a or len(_a)%2!=0 or not re.fullmatch(r"[0-9a-f]+",_a):return False
    try:ct_val=bytes.fromhex(_a).decode("utf-8",errors="surrogateescape")
    except ValueError:return False
   elif hdr.startswith("# wb-chained-external-dir: ")and not _d:
    cand_ext=hdr[len("# wb-chained-external-dir: "):]
    if not cand_ext or any(c in cand_ext for c in("\r","\n","\x00")):return False
    _d=cand_ext
   else:return False
  if cb_val is None or(ck_val=="symlink" and not ct_val):return False
  try:_b=_wrapper_script(exe_p,"" if cb_val=="none" else cb_val,external_hooks_dir=_d,chained_exec=ce_val,chained_kind=ck_val,chained_target=ct_val,)
  except ValueError:return False
  return _f==_b
 if lns[1]==PASSTHROUGH_MARKER:
  for _q in PASSTHROUGH_CLIENT_HOOKS:
   if _f==_passthrough_script(_q):return True
  if lns[2].startswith("ext_hook="):
   try:_i=shlex.split(lns[2][len("ext_hook="):])
   except ValueError:return False
   if len(_i)==1 and _i[0]:
    _j=os.path.basename(_i[0]);_n=os.path.dirname(_i[0])
    if _j in PASSTHROUGH_CLIENT_HOOKS and _n:return _f==_external_dir_passthrough_script(_n,_j)
  elif(len(lns)>=7 and lns[2]=="top=$(git rev-parse --show-toplevel 2>/dev/null || pwd)" and lns[3].startswith('ext_hook="$top"/')):
   try:_k=shlex.split(lns[3][len('ext_hook="$top"/'):])
   except ValueError:return False
   if len(_k)==1 and _k[0]:
    _l=os.path.basename(_k[0]);_o=os.path.dirname(_k[0])
    if _l in PASSTHROUGH_CLIENT_HOOKS and _o:return _f==_external_dir_passthrough_script(_o,_l)
  return False
 return False
def _is_modified_managed_hook_bytes(raw_b:bytes)->bool:
 _a=raw_b[:256].decode("utf-8",errors="replace").replace("\r\n","\n");_c=_a.split("\n")
 if len(_c)<2 or _c[0]!="#!/bin/sh" or _c[1]not in(HOOK_MARKER,PASSTHROUGH_MARKER):return False
 if len(raw_b)>4096:return True
 try:_b=raw_b.decode("utf-8")
 except UnicodeDecodeError:return True
 return not _is_valid_managed_hook_text(_b)
def _is_modified_managed_hook(path:Path)->bool:
 if not path.is_file()or path.is_symlink():return False
 try:
  st=path.lstat()
  if not stat.S_ISREG(st.st_mode):return False
  with open(path,"rb")as f:_a=f.read(4097)
  return _is_modified_managed_hook_bytes(_a)
 except OSError:return False
def _is_git_admin_managed_hooks_dir(common_real:str,hooks_dir:Path,wt_git_dir:str="")->bool:
 if not common_real or hooks_dir.is_symlink()or hooks_dir.parent.is_symlink():return False
 _a=os.path.realpath(hooks_dir)
 if _a in(os.path.join(common_real,"hooks"),os.path.join(common_real,"wb-hooks")):return True
 if wt_git_dir:
  _d=os.path.realpath(wt_git_dir)
  if _a==os.path.join(_d,"wb-hooks"):return True
 _b=os.path.join(common_real,"worktrees");_c=os.path.dirname(_a)
 if os.path.basename(_a)=="wb-hooks" and os.path.dirname(_c)==_b:return True
 return False
def _is_hooks_dir_registered_for_repo(common_real:str,rp_real:str,hooks_dir:Path,wt_git_dir:str="",_locked:bool=False,)->bool:
 _b=_repo_hooks_registry_path()
 if not _b.exists()and not _b.is_symlink():return False
 if _locked:_c=_load_repo_hooks_registry_strict(_b)
 else:
  with _hold_repo_hooks_lock():_c=_load_repo_hooks_registry_strict(_b)
 _d=os.path.realpath(hooks_dir);wt_real=os.path.realpath(wt_git_dir)if wt_git_dir else "";_a={k for k in(common_real,rp_real,wt_real)if k}
 for e in _c:
  if e.get("hooks_dir")!=_d:continue
  _e={e.get("git_dir")or "",e.get("repo")or "",e.get("worktree_git_dir")or ""}
  if _e&_a:return True
 return False
def _load_verified_admin_preserved_meta(repo:str|Path,hooks_dir:Path,wt_git_dir:str="",_registry_locked:bool=False,require_owned:bool=True,)->Optional[Dict[str,Any]]:
 _d,_b=_canonical_repo_and_git_dir(repo)
 if not _b or not _is_git_admin_managed_hooks_dir(_b,hooks_dir,wt_git_dir=wt_git_dir):return None
 meta_file=hooks_dir/".wb-preserved-hookspath.json"
 if not meta_file.is_file()or meta_file.is_symlink():return None
 if require_owned:
  _a=_is_our_managed_hook(hooks_dir/"pre-push");_e=_is_hooks_dir_registered_for_repo(_b,_d,hooks_dir,wt_git_dir=wt_git_dir,_locked=_registry_locked)
  if not _a and not _e:return None
 try:doc=json.loads(meta_file.read_text(encoding="utf-8"))
 except(OSError,ValueError)as exc:raise RuntimeError(f"cannot read {meta_file}: {exc}")from exc
 if not isinstance(doc,dict):return None
 _c=str(doc.get("installed_hooks_path")or "")
 if not _c or os.path.realpath(_c)!=os.path.realpath(hooks_dir):return None
 return doc
def install_repo_pre_push_hook(repo:str|Path,pre_push_bin:str,dry:bool=False)->Dict[str,Any]:
 _a=contextlib.nullcontext()if dry else _hold_repo_hooks_lock()
 with _a:return _install_repo_pre_push_hook_locked(repo,pre_push_bin,dry=dry)
def _list_all_worktree_roots(rp:str,clean_env:Dict[str,str],fallback_top:str="")->Tuple[List[str],bool]:
 roots:List[str]=[]
 if fallback_top:roots.append(os.path.realpath(fallback_top))
 try:
  _b=subprocess.run(["git","-C",rp,"worktree","list","--porcelain","-z"],capture_output=True,text=False,env=clean_env,timeout=5,)
  if _b.returncode!=0:return roots,False
  if _b.stdout:
   for tok in _b.stdout.split(b"\x00"):
    if tok.startswith(b"worktree "):
     _c=tok[len(b"worktree "):].decode("utf-8",errors="surrogateescape")
     if _c:
      _a=os.path.realpath(_c)
      if _a not in roots:roots.append(_a)
  return roots,True
 except(OSError,subprocess.SubprocessError):return roots,False
def _install_repo_pre_push_hook_locked(repo:str|Path,pre_push_bin:str,dry:bool=False)->Dict[str,Any]:
 if any(c in pre_push_bin for c in("\r","\n","\x00")):raise RuntimeError("refused pre-push binary path containing CR/LF/NUL control characters")
 rp=os.path.abspath(os.path.expanduser(str(repo)));common=wbconf.git_common_dir(rp)
 if not common:raise RuntimeError(f"not a Git repository: {repo}")
 clean_env={k:v for k,v in _no_replace_env().items()if k not in wbconf._GIT_CONTEXT_ENV_KEYS};raw_cfg_hp=""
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
 hooks_dir=resolve_effective_hooks_dir(rp)
 if hooks_dir is None:raise RuntimeError(f"not a Git repository: {repo}")
 real_hd=os.path.realpath(hooks_dir);real_cd=os.path.realpath(common);toplevel=resolve_worktree_toplevel(rp);real_top=os.path.realpath(toplevel)if toplevel else "";cfg_scope="--local"
 try:
  r_sc=subprocess.run(["git","-C",rp,"config","-z","--includes","--show-scope","--get-all","core.hooksPath"],capture_output=True,text=False,env=clean_env,timeout=5,)
  if r_sc.returncode==0 and r_sc.stdout:
   sc_toks=[b.decode("utf-8",errors="surrogateescape")for b in r_sc.stdout.split(b"\x00")if b]
   if len(sc_toks)>=2 and sc_toks[-2].strip().lower()=="worktree":cfg_scope="--worktree"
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
 if not in_worktree and not existing_ext_src:
  was_managed=_is_our_managed_hook(hooks_dir/"pre-push");info=install_pre_push_hook_at(hooks_dir,pre_push_bin,dry=dry)
  if not dry and not is_inherited_global_hooks_dir(rp,hooks_dir):
   rec_cb=Path(info["chained"]).name if info.get("chained")else "none"
   try:record_repo_hook_install(rp,hooks_dir,chained_backup=rec_cb,worktree_git_dir=wt_git_dir)
   except(OSError,RuntimeError):
    if not was_managed:uninstall_pre_push_hook_at(hooks_dir,recorded_chained=rec_cb)
    raise
  return info
 ext_hooks_dir=hooks_dir if existing_ext_src else(admin_dir/"wb-hooks")
 if existing_ext_src:ext_src_spec=existing_ext_src
 elif raw_cfg_hp and not os.path.isabs(os.path.expanduser(raw_cfg_hp)):ext_src_spec=raw_cfg_hp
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
 _a=contextlib.nullcontext()if dry else _hold_repo_hooks_lock()
 with _a:return _preserve_local_hooks_for_repo_locked(repo,pre_push_bin,dry=dry)
def _preserve_local_hooks_for_repo_locked(repo:str|Path,pre_push_bin:str,dry:bool=False)->Dict[str,Any]:
 rp=str(repo);_j=wbconf.git_common_dir(rp)
 if not _j:raise RuntimeError(f"not a Git repository: {repo}")
 _b=os.path.realpath(_j);local_hooks_dir=Path(_b)/"hooks";_c=local_hooks_dir/".wb-preserved-hookspath.json";_d={k:v for k,v in _no_replace_env().items()if k not in wbconf._GIT_CONTEXT_ENV_KEYS};_a=_git_config_get_strict(["git","--git-dir",_b,"config","--local","--get","core.hooksPath"],_d,)or None;had_meta_bytes:Optional[bytes]=None;historical_prev_hp:Optional[str]=_a
 if _c.is_file()and not _c.is_symlink():
  had_meta_bytes=_c.read_bytes();_g=json.loads(had_meta_bytes.decode("utf-8"))
  if isinstance(_g,dict)and "previous_local_hooks_path" in _g:historical_prev_hp=_g["previous_local_hooks_path"]
 _i=_is_our_managed_hook(local_hooks_dir/"pre-push");_k=install_pre_push_hook_at(local_hooks_dir,pre_push_bin,dry=dry)
 if not dry:
  _h=Path(_k["chained"]).name if _k.get("chained")else "none"
  try:
   rc=subprocess.run(["git","--git-dir",_b,"config","--local","core.hooksPath",str(local_hooks_dir)],capture_output=True,text=True,env=_d,timeout=5,)
   if rc.returncode!=0:raise RuntimeError(f"git config --local core.hooksPath failed: {(rc.stderr or rc.stdout).strip()}")
   eff_hd=resolve_effective_hooks_dir(rp)
   if eff_hd is None or os.path.realpath(eff_hd)!=os.path.realpath(local_hooks_dir):raise RuntimeError(f"effective core.hooksPath for {rp} resolves to {eff_hd} instead of {local_hooks_dir} " "(overridden by higher-precedence --worktree or environment Git config)")
   wbconf.atomic_write_json(_c,{"previous_local_hooks_path":historical_prev_hp,"installed_hooks_path":str(local_hooks_dir),"chained_backup":_h,},fsync_parent=True,);record_repo_hook_install(_b,local_hooks_dir,chained_backup=_h)
  except BaseException as exc:
   try:_f=_git_config_get_strict(["git","--git-dir",_b,"config","--local","--get","core.hooksPath"],_d,)or None
   except RuntimeError:_f="<unknown>"
   if _f==_a:_e=True
   else:
    try:
     if isinstance(_a,str)and _a:_l=subprocess.run(["git","--git-dir",_b,"config","--local","core.hooksPath",_a],capture_output=True,text=True,env=_d,timeout=5,);_e=_l.returncode==0
     else:_l=subprocess.run(["git","--git-dir",_b,"config","--local","--unset","core.hooksPath"],capture_output=True,text=True,env=_d,timeout=5,);_e=_l.returncode in(0,5)
    except(OSError,subprocess.SubprocessError):_e=False
   if _e:
    if had_meta_bytes is not None:
     try:_c.write_bytes(had_meta_bytes)
     except OSError:pass
    else:_c.unlink(missing_ok=True)
    if not _i:uninstall_pre_push_hook_at(local_hooks_dir,recorded_chained=_h)
   else:
    try:wbconf.atomic_write_json(_c,{"previous_local_hooks_path":historical_prev_hp,"installed_hooks_path":str(local_hooks_dir),"chained_backup":_h,},fsync_parent=True,)
    except OSError:pass
   if isinstance(exc,(KeyboardInterrupt,SystemExit)):raise
   raise RuntimeError(f"failed persisting preserved local hooks metadata: {exc}")from exc
 _k["local_hooks_dir"]=str(local_hooks_dir);return _k
def uninstall_repo_pre_push_hook(repo:str|Path,hooks_dir:Path,dry:bool=False,_registry_locked:bool=False,recorded_chained:Optional[str]=None,worktree_git_dir:str="",fallback_prev_hooks_path:Any=_UNSET,fallback_config_scope:str="--local",)->bool:
 _a=contextlib.nullcontext()if(dry or _registry_locked)else _hold_repo_hooks_lock()
 with _a:return _uninstall_repo_pre_push_hook_locked(repo,hooks_dir,dry=dry,_registry_locked=True,recorded_chained=recorded_chained,worktree_git_dir=worktree_git_dir,fallback_prev_hooks_path=fallback_prev_hooks_path,fallback_config_scope=fallback_config_scope,)
def _uninstall_repo_pre_push_hook_locked(repo:str|Path,hooks_dir:Path,dry:bool=False,_registry_locked:bool=True,recorded_chained:Optional[str]=None,worktree_git_dir:str="",fallback_prev_hooks_path:Any=_UNSET,fallback_config_scope:str="--local",)->bool:
 _j=hooks_dir/".wb-preserved-hookspath.json";_d=recorded_chained;_c=worktree_git_dir
 if not _c:
  _g={k:v for k,v in _no_replace_env().items()if k not in wbconf._GIT_CONTEXT_ENV_KEYS}
  try:
   r_sc_u=subprocess.run(["git","-C",str(repo),"config","--includes","--show-scope","--get-all","core.hooksPath"],capture_output=True,text=True,env=_g,timeout=5,)
   if r_sc_u.returncode==0 and r_sc_u.stdout.strip():
    _r=[ln for ln in r_sc_u.stdout.splitlines()if ln.strip()]
    if _r and _r[-1].split("\t",1)[0].strip().lower()=="worktree":_c=_resolve_repo_worktree_gitdir(str(repo),_g)
  except(OSError,subprocess.SubprocessError):pass
 _a=_load_verified_admin_preserved_meta(repo,hooks_dir,wt_git_dir=_c,_registry_locked=_registry_locked,require_owned=True,);_e=False;_f=False
 if _a is None and fallback_prev_hooks_path is not _UNSET:_a={"installed_hooks_path":str(hooks_dir),"previous_local_hooks_path":fallback_prev_hooks_path,"config_scope":fallback_config_scope,}
 if _a is not None:
  if isinstance(_a.get("chained_backup"),str):_d=_a["chained_backup"]
  if isinstance(_a.get("worktree_git_dir"),str)and _a["worktree_git_dir"]:_c=_a["worktree_git_dir"]
  _e=bool(_a.get("external_source_hooks_dir"))
 _w,_k=_canonical_repo_and_git_dir(repo);_o=_is_hooks_dir_registered_for_repo(_k,_w,hooks_dir,wt_git_dir=_c,_locked=_registry_locked,);_i=bool(_k and _is_git_admin_managed_hooks_dir(_k,hooks_dir,wt_git_dir=_c))
 if _a is None and not _o and not _i:return False
 _b=False
 if not _i:
  _m=_repo_hooks_registry_path()
  if _m.is_file()and not _m.is_symlink():
   _s=os.path.realpath(hooks_dir);_t=os.path.realpath(_c)if _c else "";_p=_t or _k or _w or os.path.realpath(str(repo))
   for _x in _load_repo_hooks_registry_strict(_m):
    if _x.get("hooks_dir")!=_s:continue
    _h=_x.get("worktree_git_dir")or _x.get("git_dir")or _x.get("repo")or ""
    if _h and _h!=_p:_b=True;break
 _q=contextlib.nullcontext()if(dry or _b)else _hold_hooks_dir_lock(hooks_dir)
 with _q:
  if not _b:uninstall_pre_push_hook_at(hooks_dir,dry=True,recorded_chained=_d,)
  git_base:List[str]=[];cfg_scope="--local";clean_env:Dict[str,str]={};_n=""
  if _a is not None:
   if dry:_f=True
   else:
    clean_env={k:v for k,v in _no_replace_env().items()if k not in wbconf._GIT_CONTEXT_ENV_KEYS};cfg_scope=str(_a.get("config_scope")or "--local")
    if cfg_scope not in("--local","--worktree"):cfg_scope="--local"
    if cfg_scope=="--worktree":git_base=["git","--git-dir",_c]if(_c and os.path.isdir(_c))else["git","-C",str(repo)]
    else:git_base=["git","--git-dir",_k]if _k else["git","-C",str(repo)]
    _v=str(_a.get("installed_hooks_path")or "");_l=_a.get("previous_local_hooks_path");_n=_git_config_get_strict(git_base+["config",cfg_scope,"--get","core.hooksPath"],clean_env)
    if _n and _v and os.path.realpath(os.path.expanduser(_n))==os.path.realpath(_v):
     if isinstance(_l,str)and _l:
      r_set=subprocess.run(git_base+["config",cfg_scope,"core.hooksPath",_l],capture_output=True,text=True,env=clean_env,timeout=5,)
      if r_set.returncode!=0:raise RuntimeError(f"failed restoring {cfg_scope} core.hooksPath: {(r_set.stderr or r_set.stdout).strip()}")
      _u=_git_config_get_strict(git_base+["config",cfg_scope,"--get","core.hooksPath"],clean_env)
      if _u!=_l:raise RuntimeError(f"verification failed after restoring {cfg_scope} core.hooksPath")
     else:
      r_un=subprocess.run(git_base+["config",cfg_scope,"--unset","core.hooksPath"],capture_output=True,text=True,env=clean_env,timeout=5,)
      if r_un.returncode not in(0,5):raise RuntimeError(f"failed unsetting {cfg_scope} core.hooksPath: {(r_un.stderr or r_un.stdout).strip()}")
      _u=_git_config_get_strict(git_base+["config",cfg_scope,"--get","core.hooksPath"],clean_env)
      if _u:raise RuntimeError(f"{cfg_scope} core.hooksPath remained set after --unset")
     _f=True
  try:_y=True if(dry and not _b)else(False if _b else uninstall_pre_push_hook_at(hooks_dir,dry=False,recorded_chained=_d,))
  except BaseException:
   if _f and not dry and _n and git_base:subprocess.run(git_base+["config",cfg_scope,"core.hooksPath",_n],check=False,capture_output=True,text=True,env=clean_env,timeout=5,)
   raise
  if not dry:
   if _a is not None and _j.is_file()and not _j.is_symlink():_j.unlink(missing_ok=True)
   if _e and not _b and hooks_dir.is_dir()and not hooks_dir.is_symlink():
    for _z in list(hooks_dir.iterdir()):
     if _is_our_managed_hook(_z):
      try:_z.unlink()
      except OSError:pass
    try:hooks_dir.rmdir()
    except OSError:pass
   _unrecord_repo_hook_install(repo,hooks_dir,_locked=_registry_locked,worktree_git_dir=_c)
 return bool(_y or _f or _b)
def managed_git_hooks_dir(share_dir:Optional[Path]=None)->Path:
 if share_dir is not None:return share_dir/"git-hooks"
 return Path(os.path.expanduser("~/.local/share/factorio-workbench"))/"git-hooks"
def is_inherited_global_hooks_dir(repo:str|Path,hooks_dir:Path)->bool:
 _a=os.path.realpath(hooks_dir)
 if _a==os.path.realpath(managed_git_hooks_dir()):return True
 try:
  _g,_e=resolve_global_configured_hooks_dir(Path(os.path.expanduser("~")))
  if _e is not None and _a==os.path.realpath(_e):return True
 except RuntimeError:pass
 rp=str(repo);_c=wbconf.git_common_dir(rp)
 if _c and _a==os.path.realpath(Path(_c)/"hooks"):return False
 _b=_no_replace_env()
 try:
  r=subprocess.run(["git","-C",rp,"config","--includes","--show-scope","--get-all","core.hooksPath"],capture_output=True,text=True,env=_b,timeout=5,)
  if r.returncode==0 and r.stdout.strip():
   _d=[ln for ln in r.stdout.splitlines()if ln.strip()]
   if _d:
    _f=_d[-1].split("\t",1)[0].strip().lower()
    if _f in("local","worktree"):return False
 except(OSError,subprocess.SubprocessError):pass
 return True
def resolve_effective_hooks_dir(repo:str|Path,ignore_dir:Optional[Path]=None)->Optional[Path]:
 rp=str(repo);_c=wbconf.git_common_dir(rp)
 if not _c:return None
 _b=resolve_worktree_toplevel(rp);_a=Path(_b)if _b else Path(_c)
 try:
  r=subprocess.run(["git","-C",rp,"config","-z","--path","--get","core.hooksPath"],capture_output=True,text=False,env=_no_replace_env(),timeout=5,)
  if r.returncode not in(0,1):return None
  if r.returncode==1 and(r.stderr or b"").strip():return None
  if r.returncode==0 and r.stdout:
   _e=[b.decode("utf-8",errors="surrogateescape")for b in r.stdout.split(b"\x00")if b]
   if _e:
    raw_v=_e[-1]
    if any(c in raw_v for c in("\r","\n","\x00")):raise RuntimeError(f"refused core.hooksPath containing CR/LF/NUL control characters in {rp}")
    _d=Path(os.path.expanduser(raw_v))
    if not _d.is_absolute():_d=_a/_d
    if ignore_dir is None or os.path.realpath(_d)!=os.path.realpath(ignore_dir):return _d
 except RuntimeError:raise
 except(OSError,subprocess.SubprocessError):return None
 return Path(_c)/"hooks"
def _is_our_managed_hook(path:Path)->bool:
 if not path.is_file()or path.is_symlink():return False
 try:
  st=path.lstat()
  if not stat.S_ISREG(st.st_mode)or st.st_size>4096:return False
  with open(path,encoding="utf-8",errors="replace")as f:_a=f.read(4096)
  return _is_valid_managed_hook_text(_a)
 except OSError:return False
def _is_our_managed_pre_push_wrapper(path:Path)->bool:
 if not path.is_file()or path.is_symlink():return False
 try:
  st=path.lstat()
  if not stat.S_ISREG(st.st_mode)or st.st_size>4096:return False
  with open(path,encoding="utf-8",errors="replace")as f:_a=f.read(4096)
  _b=_a.replace("\r\n","\n");lns=_b.split("\n");return len(lns)>=4 and lns[0]=="#!/bin/sh" and lns[1]==HOOK_MARKER and _is_valid_managed_hook_text(_a)
 except OSError:return False
def _is_active_managed_pre_push(path:Path)->bool:
 if not _is_our_managed_pre_push_wrapper(path)or not os.access(path,os.X_OK):return False
 try:
  with open(path,encoding="utf-8",errors="replace")as f:_c=f.read(4096).replace("\r\n","\n")
  lns=_c.split("\n");_b=shlex.split(lns[-2]);_a=_b[1]if len(_b)>=2 else "";return bool(_a and os.path.isfile(_a)and os.access(_a,os.X_OK))
 except(OSError,ValueError):return False
def _wrapper_script(pre_push_bin:str,chained_name:str="",external_hooks_dir:str="",chained_exec:Optional[bool]=None,chained_kind:Optional[str]=None,chained_target:str="",)->str:
 _reject_control_chars_in_hook_spec(pre_push_bin,"pre-push binary path");_reject_control_chars_in_hook_spec(chained_name,"chained backup name");_reject_control_chars_in_hook_spec(external_hooks_dir,"external hooks directory");rec=chained_name if chained_name else "none";_a=["#!/bin/sh",HOOK_MARKER,f"# wb-chained-backup: {rec}",]
 if rec!="none" and chained_exec is not None:_a.append(f"# wb-chained-exec: {'1' if chained_exec else '0'}")
 if rec!="none" and chained_kind in("file","symlink"):
  _a.append(f"# wb-chained-kind: {chained_kind}")
  if chained_kind=="symlink" and chained_target:hex_t=chained_target.encode("utf-8",errors="surrogateescape").hex();_a.append(f"# wb-chained-target-hex: {hex_t}")
 if external_hooks_dir:_a.append(f"# wb-chained-external-dir: {external_hooks_dir}")
 _a.append(f'exec {shlex.quote(pre_push_bin)} run --invoked-hook "$0" -- "$@"');_a.append("");out=NL.join(_a)
 if len(out.encode("utf-8",errors="surrogateescape"))>4096:raise ValueError("generated pre-push wrapper exceeds 4096-byte budget")
 return out
def _parse_managed_pre_push_wrapper_meta(path:Path)->Optional[Dict[str,Any]]:
 if not _is_our_managed_hook(path):return None
 try:_b=path.read_bytes()
 except OSError:return None
 if len(_b)>4096:return None
 _c=_b.decode("utf-8",errors="replace");meta:Dict[str,Any]={"has_backup":False,"backup_path":None,"chained_exec":None,"chained_kind":None,"chained_target":"","external_dir":None,}
 for ln in _c.splitlines():
  if ln.startswith("# wb-chained-backup:"):
   meta["has_backup"]=True;val=ln.split(":",1)[1].strip()
   if val and val!="none" and "/" not in val and val.startswith("pre-push.wb-chained"):meta["backup_path"]=path.parent/val
  elif ln.startswith("# wb-chained-exec:"):
   val=ln.split(":",1)[1].strip()
   if val in("0","1"):meta["chained_exec"]=(val=="1")
  elif ln.startswith("# wb-chained-kind:"):
   val=ln.split(":",1)[1].strip()
   if val in("file","symlink"):meta["chained_kind"]=val
  elif ln.startswith("# wb-chained-target-hex:"):
   _a=ln.split(":",1)[1].strip()
   if _a and len(_a)%2==0 and re.fullmatch(r"[0-9a-f]+",_a):
    try:meta["chained_target"]=bytes.fromhex(_a).decode("utf-8",errors="surrogateescape")
    except ValueError:pass
  elif ln.startswith("# wb-chained-external-dir:"):
   val=ln.split(":",1)[1].strip()
   if val:meta["external_dir"]=val
 return meta
def _read_recorded_chained_kind_and_target(path:Path)->Tuple[Optional[str],str]:m=_parse_managed_pre_push_wrapper_meta(path);return(m["chained_kind"],m["chained_target"])if m is not None else(None,"")
def _read_recorded_chained_exec(path:Path)->Optional[bool]:m=_parse_managed_pre_push_wrapper_meta(path);return m["chained_exec"]if m is not None else None
def _read_recorded_external_hooks_dir(path:Path)->Optional[str]:m=_parse_managed_pre_push_wrapper_meta(path);return m["external_dir"]if m is not None else None
def _read_recorded_chained_backup(path:Path)->Tuple[bool,Optional[Path]]:m=_parse_managed_pre_push_wrapper_meta(path);return(bool(m["has_backup"]),m["backup_path"])if m is not None else(False,None)
def _passthrough_script(hook_name:str)->str:
 return NL.join(['#!/bin/sh',PASSTHROUGH_MARKER,'common=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || git rev-parse --git-common-dir 2>/dev/null || true)','[ -n "$common" ] || exit 0',f'local_hook="$common/hooks/{hook_name}"','if [ -f "$local_hook" ] && [ -x "$local_hook" ] && [ "$local_hook" != "$0" ]; then','  exec "$local_hook" "$@"','fi','exit 0',''])
def _list_chained_backups(hooks_dir:Path)->List[Path]:
 numbered:List[Tuple[int,Path]]=[]
 if not os.path.isdir(hooks_dir):return[]
 try:
  with os.scandir(hooks_dir)as it:
   for _a in it:
    nm=_a.name
    if nm=="pre-push.wb-chained":numbered.append((1,hooks_dir/nm))
    elif nm.startswith("pre-push.wb-chained."):
     suf=nm[len("pre-push.wb-chained."):]
     if suf.isdigit()and int(suf)>=2:numbered.append((int(suf),hooks_dir/nm))
 except OSError:return[]
 numbered.sort(key=lambda pair:pair[0]);return[p for _idx,p in numbered]
def _next_chained_backup_slot(hooks_dir:Path,existing_backups:Optional[List[Path]]=None)->Path:
 _b=existing_backups if existing_backups is not None else _list_chained_backups(hooks_dir);_a=hooks_dir/"pre-push.wb-chained"
 if not _b and not os.path.lexists(_a):return _a
 _c={1}
 for p in _b:
  if p.name.startswith("pre-push.wb-chained."):
   suf=p.name[len("pre-push.wb-chained."):]
   if suf.isdigit():_c.add(int(suf))
 idx=max(_c)+1
 while os.path.lexists(hooks_dir/f"pre-push.wb-chained.{idx}"):idx+=1
 return hooks_dir/f"pre-push.wb-chained.{idx}"
def install_pre_push_hook_at(hooks_dir:Path,pre_push_bin:str,dry:bool=False,on_mutated:Optional[Callable[[Path],None]]=None,on_before_mutate:Optional[Callable[[Path,Optional[Path]],None]]=None,external_hooks_dir:str="",)->Dict[str,Any]:
 _k=contextlib.nullcontext()if dry else _hold_hooks_dir_lock(hooks_dir)
 with _k:
  target=hooks_dir/"pre-push"
  if _is_modified_managed_hook(target):raise RuntimeError(f"modified workbench hook wrapper conflict at {target}; preserving customized hook untouched")
  dest_bak:Optional[Path]=None;_a="";selected_chained_exec:Optional[bool]=None;selected_chained_kind:Optional[str]=None;selected_chained_target:str=""
  if _is_our_managed_pre_push_wrapper(target):
   _m,rec_p=_read_recorded_chained_backup(target);selected_chained_exec=_read_recorded_chained_exec(target);selected_chained_kind,selected_chained_target=_read_recorded_chained_kind_and_target(target)
   if _m:
    if rec_p is not None and not os.path.lexists(rec_p):raise RuntimeError(f"recorded chained pre-push backup is missing ({rec_p}); refusing reinstall so missing backup reference is preserved")
    _a=rec_p.name if rec_p is not None else ""
    if rec_p is not None:
     if selected_chained_exec is None:selected_chained_exec=bool(rec_p.is_file()and os.access(rec_p,os.X_OK))
     if selected_chained_kind is None:
      if rec_p.is_symlink():selected_chained_kind="symlink";selected_chained_target=os.readlink(rec_p)
      elif rec_p.is_file():selected_chained_kind="file"
   else:
    _e=_list_chained_backups(hooks_dir);_a=_e[-1].name if _e else ""
    if _e:
     lbk=_e[-1]
     if selected_chained_exec is None:selected_chained_exec=bool(lbk.is_file()and os.access(lbk,os.X_OK))
     if selected_chained_kind is None:
      if lbk.is_symlink():selected_chained_kind="symlink";selected_chained_target=os.readlink(lbk)
      elif lbk.is_file():selected_chained_kind="file"
  elif os.path.lexists(target):
   _h=target.lstat()
   if stat.S_ISLNK(_h.st_mode):selected_chained_kind="symlink";selected_chained_target=os.readlink(target);selected_chained_exec=bool(target.is_file()and os.access(target,os.X_OK))
   elif stat.S_ISREG(_h.st_mode):selected_chained_kind="file";selected_chained_exec=bool((_h.st_mode&0o111)!=0)
   else:selected_chained_exec=False
   _d=_list_chained_backups(hooks_dir);_c=_d[-1]if _d else None;_b=False
   if _c is not None:
    if target.is_symlink()and _c.is_symlink():
     try:_b=(os.readlink(target)==os.readlink(_c))
     except OSError:_b=False
    elif target.is_file()and not target.is_symlink()and _c.is_file()and not _c.is_symlink():_i=_h.st_mode&0o7777;_l=_c.lstat().st_mode&0o7777;_b=(_i==_l)and(target.read_bytes()==_c.read_bytes())
   if _b and _c is not None:_a=_c.name
   else:dest_bak=_next_chained_backup_slot(hooks_dir,_d);_a=dest_bak.name
  _g=_wrapper_script(pre_push_bin,_a,external_hooks_dir=external_hooks_dir,chained_exec=selected_chained_exec if _a else None,chained_kind=selected_chained_kind if _a else None,chained_target=selected_chained_target if(_a and selected_chained_kind=="symlink")else "",)
  if not _is_valid_managed_hook_text(_g):raise RuntimeError(f"generated pre-push wrapper for {target} failed template validation")
  _f=str(hooks_dir/_a)if _a else ""
  if dry:return{"hook":str(target),"chained":_f,"preserved":dest_bak is not None}
  if hooks_dir.is_symlink()or(os.path.lexists(hooks_dir)and not hooks_dir.is_dir()):raise RuntimeError(f"refused symlinked or non-directory Git hooks directory: {hooks_dir}")
  hooks_dir.mkdir(parents=True,exist_ok=True);_j=os.open(str(hooks_dir),os.O_RDONLY|getattr(os,"O_DIRECTORY",0)|getattr(os,"O_NOFOLLOW",0))
  try:
   if not os.path.samestat(os.fstat(_j),os.lstat(hooks_dir)):raise RuntimeError(f"concurrent replacement on Git hooks directory: {hooks_dir}")
  finally:os.close(_j)
  fd,_o=tempfile.mkstemp(prefix=".pre-push.",suffix=".tmp",dir=str(hooks_dir));tmp=Path(_o);_n=_g.encode("utf-8")
  try:
   try:os.fchmod(fd,0o600);wbconf.write_all_bytes(fd,_n);os.fsync(fd);os.fchmod(fd,0o755)
   finally:os.close(fd)
   if os.environ.get("WB_SIMULATE_HOOK_WRITE_FAIL")=="1":raise OSError("Simulated pre-push wrapper staging failure")
   moved_backup:Optional[Path]=None
   if dest_bak is not None and os.path.lexists(target):
    if on_before_mutate is not None:on_before_mutate(dest_bak,target)
    _create_backup_noreplace("pre-push",dest_bak.name,hooks_dir=hooks_dir);moved_backup=dest_bak
   try:
    if on_before_mutate is not None:on_before_mutate(target,tmp)
    os.replace(tmp,target)
   except BaseException:
    if moved_backup is not None and os.path.lexists(moved_backup):
     if not os.path.lexists(target):os.replace(moved_backup,target)
     else:moved_backup.unlink(missing_ok=True)
    raise
   if moved_backup is not None and on_mutated is not None:on_mutated(moved_backup)
   if on_mutated is not None:on_mutated(target)
   wbconf.fsync_dir(hooks_dir)
  finally:
   if os.path.lexists(tmp):tmp.unlink(missing_ok=True)
  return{"hook":str(target),"chained":_f,"preserved":dest_bak is not None}
def _validate_recorded_chained_backup_err(wrapper_p:Optional[Path],rec_p:Path)->Optional[str]:
 try:_d=rec_p.lstat()
 except OSError:return f"recorded chained pre-push backup is missing ({rec_p})"
 _c,_a=_read_recorded_chained_kind_and_target(wrapper_p)if(wrapper_p is not None and wrapper_p.is_file())else(None,"");_b=_read_recorded_chained_exec(wrapper_p)if(wrapper_p is not None and wrapper_p.is_file())else None
 if _c=="symlink":
  if not stat.S_ISLNK(_d.st_mode):return f"recorded symlink chained pre-push backup changed entry type ({rec_p})"
  try:_e=os.readlink(rec_p)
  except OSError:_e=""
  if _a and _e!=_a:return f"recorded symlink chained pre-push backup target changed ({rec_p})"
  try:dst_st:Optional[os.stat_result]=rec_p.stat()
  except OSError:
   if _b is True or not _a:return f"recorded symlink chained pre-push backup is dangling ({rec_p})"
   dst_st=None
  if dst_st is not None and not stat.S_ISREG(dst_st.st_mode):return f"recorded symlink chained pre-push backup points to non-regular file ({rec_p})"
 elif wrapper_p is None and stat.S_ISLNK(_d.st_mode):
  try:dst_st=rec_p.stat()
  except OSError:return f"recorded symlink chained pre-push backup is dangling ({rec_p})"
  if not stat.S_ISREG(dst_st.st_mode):return f"recorded symlink chained pre-push backup points to non-regular file ({rec_p})"
 else:
  if stat.S_ISLNK(_d.st_mode):return f"recorded regular-file chained pre-push backup was replaced by a symlink ({rec_p})"
  if not stat.S_ISREG(_d.st_mode):return f"recorded chained pre-push backup is not a regular file ({rec_p})"
 if _b is True and not os.access(rec_p,os.X_OK):return f"recorded executable chained pre-push backup lost execute permission ({rec_p})"
 return None
def uninstall_pre_push_hook_at(hooks_dir:Path,dry:bool=False,recorded_chained:Optional[str]=None,)->bool:
 _f=contextlib.nullcontext()if dry else _hold_hooks_dir_lock(hooks_dir)
 with _f:
  target=hooks_dir/"pre-push"
  if _is_modified_managed_hook(target):raise RuntimeError(f"modified workbench hook wrapper conflict at {target}; preserving customized hook untouched")
  _b=_list_chained_backups(hooks_dir);_d=_is_our_managed_pre_push_wrapper(target);explicit_rec:Optional[Path]=None;_a=False
  if recorded_chained is not None:
   _a=True
   if recorded_chained and recorded_chained!="none" and "/" not in recorded_chained and recorded_chained.startswith("pre-push.wb-chained"):explicit_rec=hooks_dir/recorded_chained
  if _d:
   _c,_e=_read_recorded_chained_backup(target)
   if not _c and _a:_c=True;_e=explicit_rec
   restore_src:Optional[Path]=None
   if _c:
    if _e is not None:
     berr_u=_validate_recorded_chained_backup_err(target,_e)
     if berr_u:raise RuntimeError(f"{berr_u}; retaining wrapper at {target} and registry entry for recovery")
     restore_src=_e
   elif _b:
    berr_b=_validate_recorded_chained_backup_err(target,_b[-1])
    if berr_b:raise RuntimeError(f"{berr_b}; retaining wrapper at {target} and registry entry for recovery")
    restore_src=_b[-1]
   if dry:return True
   if restore_src is not None:os.replace(restore_src,target)
   else:target.unlink()
   wbconf.fsync_dir(hooks_dir);return True
  if explicit_rec is not None and not os.path.lexists(target):
   berr_e=_validate_recorded_chained_backup_err(None,explicit_rec)
   if berr_e:raise RuntimeError(f"{berr_e}; retaining registry entry for recovery")
   if dry:return True
   os.replace(explicit_rec,target);wbconf.fsync_dir(hooks_dir);return True
  return False
def _git_env_for_home(home_dir:Path)->Dict[str,str]:
 env=dict(os.environ);env["HOME"]=str(home_dir)
 if "XDG_CONFIG_HOME" not in env:env["XDG_CONFIG_HOME"]=str(home_dir/".config")
 return env
def resolve_global_configured_hooks_dir(home_dir:Path)->Tuple[str,Optional[Path]]:
 _c=_git_env_for_home(home_dir);_e=Path(os.path.expanduser(_c.get("XDG_CONFIG_HOME")or str(home_dir/".config")));_d=[_e/"git"/"config",home_dir/".gitconfig"];_a=""
 for cf in _d:
  if not cf.exists()and not cf.is_symlink():continue
  try:r=subprocess.run(["git","config","-z","--file",str(cf),"--includes","--get-all","core.hooksPath"],capture_output=True,text=False,env=_c,timeout=5,)
  except(OSError,subprocess.SubprocessError)as exc:raise RuntimeError(f"git config --file {cf} core.hooksPath failed: {exc}")from exc
  if r.returncode==1 and not(r.stderr or b"").strip():continue
  if r.returncode!=0:err_s=((r.stderr or b"")or(r.stdout or b"")).decode("utf-8",errors="replace").strip();raise RuntimeError(f"git config --file {cf} core.hooksPath failed (exit {r.returncode}): {err_s}")
  _f=[b.decode("utf-8",errors="surrogateescape")for b in(r.stdout or b"").split(b"\x00")if b]
  for v_item in _f:
   if any(c in v_item for c in("\r","\n","\x00")):raise RuntimeError(f"refused global core.hooksPath containing CR/LF/NUL control characters in {cf}")
  if _f:_a=_f[-1]
 if not _a:return "",None
 _b=os.path.expanduser(_a);return _a,(Path(_b)if os.path.isabs(_b)else None)
def inspect_global_pre_push_hook(home_dir:Optional[Path]=None,timeout:float=0.25)->str:
 h=home_dir if home_dir is not None else Path(os.path.expanduser("~"));_e=Path(os.path.expanduser(os.environ.get("XDG_CONFIG_HOME")or str(h/".config")));_d=_e/"git"/"config";_b=h/".gitconfig";raw_val:Optional[str]=None;_a=False
 for cf in(_d,_b):
  if cf.is_file():
   _h,_f=_parse_local_git_config_hooks_path(str(cf))
   if _h is not None:raw_val=_h
   if _f:_a=True
 if _a:
  if timeout<=0:return ""
  _g=_git_env_for_home(h)
  for cf in(_d,_b):
   if not cf.is_file():continue
   try:
    r=subprocess.run(["git","config","--file",str(cf),"--includes","--get-all","core.hooksPath"],capture_output=True,text=True,env=_g,timeout=timeout,);_i=[ln.strip()for ln in(r.stdout or "").splitlines()if ln.strip()]
    if r.returncode==0 and _i:raw_val=_i[-1]
   except subprocess.TimeoutExpired:return "[deferred: use --deep]"
   except(OSError,subprocess.SubprocessError):pass
 if not raw_val:return "UNGATED GLOBAL HOOKS: global core.hooksPath is not configured (run ./install.sh)"
 _c=os.path.expanduser(raw_val)
 if not os.path.isabs(_c):return f"UNGATED GLOBAL HOOKS: global core.hooksPath is relative ({raw_val!r})"
 gabs=Path(_c)
 if not _is_active_managed_pre_push(gabs/"pre-push"):return f"UNGATED GLOBAL HOOKS: {gabs/'pre-push'} is missing or non-executable (run ./install.sh)"
 return ""
def hook_inventory_paths_for_dir(hooks_dir:Path)->List[Path]:_a=_list_chained_backups(hooks_dir);_b=_next_chained_backup_slot(hooks_dir,_a);return[hooks_dir/"pre-push"]+_a+[_b]
def _global_wrapped_registry_path(share_dir:Path)->Path:return share_dir/"git-hooks-wrapped.json"
def _load_tracked_global_wrapped_entries(share_dir:Path)->List[Dict[str,str]]:
 reg_p=_global_wrapped_registry_path(share_dir)
 if reg_p.is_symlink():raise RuntimeError(f"refused symlinked global wrapped hooks registry: {reg_p}")
 if not reg_p.exists():return[]
 try:
  doc=json.loads(reg_p.read_text(encoding="utf-8"))
  if not isinstance(doc,list):raise ValueError("global wrapped hooks registry must be a JSON list")
  out:List[Dict[str,str]]=[]
  for _a in doc:
   if isinstance(_a,str)and _a:out.append({"hooks_dir":_a})
   elif isinstance(_a,dict)and isinstance(_a.get("hooks_dir"),str)and _a["hooks_dir"]:
    entry:Dict[str,str]={"hooks_dir":str(_a["hooks_dir"])}
    if isinstance(_a.get("chained_backup"),str)and _a["chained_backup"]:entry["chained_backup"]=str(_a["chained_backup"])
    out.append(entry)
   else:raise ValueError("invalid global wrapped hooks registry entry")
  return out
 except(OSError,ValueError)as exc:raise RuntimeError(f"corrupted global wrapped hooks registry {reg_p}: {exc}")from exc
def load_tracked_global_wrapped_dirs(share_dir:Path)->List[str]:return[e["hooks_dir"]for e in _load_tracked_global_wrapped_entries(share_dir)]
def _record_global_wrapped_dir(share_dir:Path,hooks_dir:Path,chained_backup:str="none",on_mutated:Optional[Callable[[Path],None]]=None,on_before_mutate:Optional[Callable[[Path,Optional[Path]],None]]=None,)->List[str]:
 reg_p=_global_wrapped_registry_path(share_dir);entries=_load_tracked_global_wrapped_entries(share_dir);_c=os.path.realpath(str(hooks_dir));_b=chained_backup if chained_backup else "none";_f=False;_a=False
 for e in entries:
  if e["hooks_dir"]==_c:
   _f=True
   if e.get("chained_backup")!=_b:e["chained_backup"]=_b;_a=True
   break
 if not _f:entries.append({"hooks_dir":_c,"chained_backup":_b});_a=True
 if _a:
  share_dir.mkdir(parents=True,exist_ok=True);rfd,_g=tempfile.mkstemp(prefix=f".{reg_p.name}.",suffix=".tmp",dir=str(share_dir));_d=Path(_g);_e=(json.dumps(entries,indent=2,sort_keys=True)+"\n").encode("utf-8")
  try:
   try:os.fchmod(rfd,0o600);wbconf.write_all_bytes(rfd,_e);os.fsync(rfd)
   finally:os.close(rfd)
   if on_before_mutate is not None:on_before_mutate(reg_p,_d)
   os.replace(_d,reg_p);wbconf.fsync_dir(share_dir)
  finally:
   if os.path.lexists(_d):_d.unlink(missing_ok=True)
  if on_mutated is not None:on_mutated(reg_p)
 return[e["hooks_dir"]for e in entries]
def install_global_git_hooks(home_dir:Path,share_dir:Path,pre_push_bin:str,dry:bool=False,on_mutated:Optional[Callable[[Path],None]]=None,on_before_mutate:Optional[Callable[[Path,Optional[Path]],None]]=None,on_before_gitconfig_hookspath:Optional[Callable[[Path,Path],None]]=None,)->Dict[str,Any]:
 _b=home_dir/".gitconfig";gdir=managed_git_hooks_dir(share_dir);_e=_git_env_for_home(home_dir);_g=Path(os.path.expanduser(_e.get("XDG_CONFIG_HOME")or str(home_dir/".config")));_c=_g/"git"/"config"
 if share_dir.is_symlink()or gdir.is_symlink()or(os.path.lexists(gdir)and not gdir.is_dir()):raise RuntimeError(f"refused symlinked or non-directory managed Git hooks directory: {gdir}")
 existing_raw,_a=resolve_global_configured_hooks_dir(home_dir)
 if existing_raw:
  if _a is None:raise RuntimeError(f"global core.hooksPath is relative ({existing_raw!r}); set an absolute core.hooksPath " "or unset it so workbench pre-push enforcement applies deterministically across repositories")
  if os.path.realpath(_a)!=os.path.realpath(gdir):_j=install_pre_push_hook_at(_a,pre_push_bin,dry=dry,on_mutated=on_mutated,on_before_mutate=on_before_mutate);_h=Path(_j["chained"]).name if _j.get("chained")else "none";_f=(load_tracked_global_wrapped_dirs(share_dir)if dry else _record_global_wrapped_dir(share_dir,_a,chained_backup=_h,on_mutated=on_mutated,on_before_mutate=on_before_mutate));return{"mode":"wrapped-existing","hooks_dir":str(_a),"wrapped_dirs":_f,"chained_backup":_h,"gitconfig":str(_b),"detail":_j,}
 for cfg_cand in(_b,_c):
  if cfg_cand.is_symlink():raise RuntimeError(f"refused writing through symlinked Git config {cfg_cand} (-> {os.path.realpath(cfg_cand)}); " "configure core.hooksPath explicitly in your dotfiles or replace the symlink with a regular file")
 if not dry:
  gdir.mkdir(parents=True,exist_ok=True);install_pre_push_hook_at(gdir,pre_push_bin,dry=False,on_mutated=on_mutated,on_before_mutate=on_before_mutate);pending_swaps:List[Tuple[Path,Path]]=[]
  try:
   for hname in PASSTHROUGH_CLIENT_HOOKS:
    hp=gdir/hname;_l=_passthrough_script(hname).encode("utf-8")
    if hp.is_file()and not hp.is_symlink()and os.access(hp,os.X_OK):
     try:
      if hp.read_bytes()==_l:continue
     except OSError:pass
    if not os.path.lexists(hp)or _is_our_managed_hook(hp):
     pfd,_k=tempfile.mkstemp(prefix=f".{hname}.",suffix=".tmp",dir=str(gdir));tmp=Path(_k)
     try:os.fchmod(pfd,0o600);wbconf.write_all_bytes(pfd,_l);os.fsync(pfd);os.fchmod(pfd,0o755)
     except BaseException:os.close(pfd);tmp.unlink(missing_ok=True);raise
     os.close(pfd);pending_swaps.append((tmp,hp))
   for tmp,hp in pending_swaps:
    if on_before_mutate is not None:on_before_mutate(hp,tmp)
    os.replace(tmp,hp)
    if on_mutated is not None:on_mutated(hp)
  finally:
   for _d,_m in pending_swaps:
    if os.path.lexists(_d):_d.unlink(missing_ok=True)
  if pending_swaps:wbconf.fsync_dir(gdir)
  for _i in NON_PASSTHROUGH_SPECIAL_HOOKS:
   lp=gdir/_i
   if _is_our_managed_hook(lp):
    if on_before_mutate is not None:on_before_mutate(lp,None)
    lp.unlink()
    if on_mutated is not None:on_mutated(lp)
  if on_before_gitconfig_hookspath is not None:on_before_gitconfig_hookspath(_b,gdir)
  rc_cfg=subprocess.run(["git","config","--file",str(_b),"core.hooksPath",str(gdir)],capture_output=True,text=True,env=_e,timeout=5,)
  if rc_cfg.returncode!=0:raise RuntimeError(f"git config core.hooksPath failed: {(rc_cfg.stderr or rc_cfg.stdout).strip()}")
  if on_mutated is not None:on_mutated(_b)
 return{"mode":"global-hooks-path","hooks_dir":str(gdir),"gitconfig":str(_b),}
def uninstall_global_git_hooks(home_dir:Path,share_dir:Path,state_entry:Optional[Dict[str,Any]]=None)->None:
 gitconfig=home_dir/".gitconfig";gdir=managed_git_hooks_dir(share_dir);_f=_git_env_for_home(home_dir);_k=(state_entry or{}).get("mode");_a=(state_entry or{}).get("hooks_dir");wrapped_entries=_load_tracked_global_wrapped_entries(share_dir);wrapped_rec_map:Dict[str,Optional[str]]={e["hooks_dir"]:e.get("chained_backup")for e in wrapped_entries};wrapped_candidates:List[str]=[e["hooks_dir"]for e in wrapped_entries]
 for _d in(state_entry or{}).get("wrapped_dirs")or[]:
  if isinstance(_d,str)and _d and _d not in wrapped_candidates:wrapped_candidates.append(_d)
 if _k=="wrapped-existing" and isinstance(_a,str)and _a:
  if _a not in wrapped_candidates:wrapped_candidates.append(_a)
  if _a not in wrapped_rec_map and isinstance((state_entry or{}).get("chained_backup"),str):wrapped_rec_map[_a]=str((state_entry or{})["chained_backup"])
 remaining_wrapped:List[Dict[str,str]]=[];wrap_failures:List[str]=[]
 for _j in wrapped_candidates:
  wd_p=Path(_j);_e=wrapped_rec_map.get(_j);rem_item:Dict[str,str]={"hooks_dir":_j}
  if _e:rem_item["chained_backup"]=_e
  if not wd_p.is_dir():wrap_failures.append(f"wrapped global hooks directory unavailable: {wd_p}");remaining_wrapped.append(rem_item);continue
  try:uninstall_pre_push_hook_at(wd_p,recorded_chained=_e)
  except(OSError,RuntimeError)as exc:wrap_failures.append(f"{wd_p}: {exc}");remaining_wrapped.append(rem_item)
 _g=_global_wrapped_registry_path(share_dir)
 if remaining_wrapped:share_dir.mkdir(parents=True,exist_ok=True);wbconf.atomic_write_json(_g,remaining_wrapped,fsync_parent=True)
 elif _g.exists():_g.unlink(missing_ok=True)
 if wrap_failures:raise RuntimeError("failed restoring wrapped global hooks: "+"; ".join(wrap_failures))
 _b=False
 if gitconfig.exists()or gitconfig.is_symlink():
  _h=_git_config_get_strict(["git","config","--file",str(gitconfig),"--get","core.hooksPath"],_f);cur=os.path.expanduser(_h)if _h else ""
  if cur and os.path.realpath(cur)==os.path.realpath(gdir):_b=True
 _c=False
 if gdir.is_dir():_c=any(not _is_our_managed_hook(child)for child in gdir.iterdir())
 if _b and not _c:
  if gitconfig.is_symlink():raise RuntimeError(f"refused modifying symlinked Git config {gitconfig}")
  try:r_un=subprocess.run(["git","config","--file",str(gitconfig),"--unset","core.hooksPath"],capture_output=True,text=True,env=_f,timeout=5,)
  except(OSError,subprocess.SubprocessError)as exc:raise RuntimeError(f"git config --unset core.hooksPath failed: {exc}")from exc
  if r_un.returncode not in(0,5):raise RuntimeError(f"git config --unset core.hooksPath failed (exit {r_un.returncode}): {(r_un.stderr or r_un.stdout).strip()}")
  _i=_git_config_get_strict(["git","config","--file",str(gitconfig),"--get","core.hooksPath"],_f)
  if _i:
   rem=os.path.expanduser(_i)
   if os.path.realpath(rem)==os.path.realpath(gdir):raise RuntimeError("global core.hooksPath still points to managed git-hooks dir after --unset")
 if gdir.is_dir():
  uninstall_pre_push_hook_at(gdir)
  if not(_c and _b):
   for child in list(gdir.iterdir()):
    if _is_our_managed_hook(child):
     try:child.unlink()
     except OSError:pass
   try:gdir.rmdir()
   except OSError:pass
def uninstall_global_pre_push_cli(hooks_dir:Path,dry:bool=False)->bool:
 h=Path(os.path.expanduser("~"));sh=Path(os.path.expanduser("~/.local/share/factorio-workbench"));gdir=managed_git_hooks_dir(sh);_c=sh/"manifest.json";state_entry:Optional[Dict[str,Any]]=None
 if _c.is_file()and not _c.is_symlink():
  try:
   _j=json.loads(_c.read_text(encoding="utf-8"))
   if isinstance(_j,dict)and isinstance(_j.get("git_hooks"),dict):state_entry=_j["git_hooks"]
  except(OSError,ValueError):pass
 _a=_load_tracked_global_wrapped_entries(sh);_d=h/".gitconfig";_i=_git_env_for_home(h);_b=False
 if _d.exists()or _d.is_symlink():
  _h=_git_config_get_strict(["git","config","--file",str(_d),"--get","core.hooksPath"],_i);cur=os.path.expanduser(_h)if _h else ""
  if cur and os.path.realpath(cur)==os.path.realpath(gdir):_b=True
 _f=bool(gdir.is_dir()and any(_is_our_managed_hook(c)for c in gdir.iterdir()));_e=_is_our_managed_pre_push_wrapper(hooks_dir/"pre-push");_g=bool(_b or _f or _a or _e)
 if dry:
  for we in _a:
   wp=Path(we["hooks_dir"])
   if wp.is_dir():uninstall_pre_push_hook_at(wp,dry=True,recorded_chained=we.get("chained_backup"))
  if gdir.is_dir():uninstall_pre_push_hook_at(gdir,dry=True)
  if _e and os.path.realpath(hooks_dir)!=os.path.realpath(gdir):uninstall_pre_push_hook_at(hooks_dir,dry=True)
  return _g
 uninstall_global_git_hooks(h,sh,state_entry)
 if _is_our_managed_pre_push_wrapper(hooks_dir/"pre-push"):uninstall_pre_push_hook_at(hooks_dir,dry=False)
 return _g
def _verify_and_discover_chained_pre_push_hooks(repo:str,invoked_hook:Optional[str]=None,)->Tuple[List[Path],Optional[str]]:
 candidates:List[Path]=[];invoked_real=os.path.realpath(invoked_hook)if invoked_hook else "";delegate_to_repo_local=True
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
 if invoked_hook:
  ih=Path(invoked_hook);ext_spec=_read_recorded_external_hooks_dir(ih);has_rec,rec_p=_read_recorded_chained_backup(ih)
  if has_rec:
   if rec_p is not None:
    berr=_validate_recorded_backup(ih,rec_p)
    if berr:return[],berr
    candidates.append(rec_p)
  elif ext_spec is None:
   ih_backups=_list_chained_backups(ih.parent)
   if ih_backups:candidates.append(ih_backups[-1])
  if ext_spec is not None:candidates.append(_resolve_ext_hook_spec(ext_spec)/"pre-push");delegate_to_repo_local=False
  else:
   managed_gdir=os.path.realpath(managed_git_hooks_dir())
   if os.path.realpath(ih.parent)!=managed_gdir:delegate_to_repo_local=False
 if delegate_to_repo_local:
  common=wbconf.git_common_dir(repo)
  if common:
   ch_dir=Path(common)/"hooks"
   if _is_our_managed_hook(ch_dir/"pre-push"):
    ext_cspec=_read_recorded_external_hooks_dir(ch_dir/"pre-push");has_crec,crec_p=_read_recorded_chained_backup(ch_dir/"pre-push")
    if has_crec:
     if crec_p is not None:
      berr_c=_validate_recorded_backup(ch_dir/"pre-push",crec_p)
      if berr_c:return[],berr_c
      candidates.append(crec_p)
    elif ext_cspec is None:
     ch_baks=_list_chained_backups(ch_dir)
     if ch_baks:candidates.append(ch_baks[-1])
    if ext_cspec is not None:candidates.append(_resolve_ext_hook_spec(ext_cspec)/"pre-push")
   else:candidates.append(ch_dir/"pre-push")
 out:List[Path]=[];seen:Set[str]=set()
 for cand in candidates:
  if not cand.is_file():continue
  real_c=os.path.realpath(cand)
  if real_c==invoked_real or real_c in seen:continue
  if _is_our_managed_hook(cand):continue
  if not os.access(cand,os.X_OK):continue
  seen.add(real_c);out.append(cand)
 return out,None
def discover_chained_pre_push_hooks(repo:str,invoked_hook:Optional[str]=None)->List[Path]:_a,_b=_verify_and_discover_chained_pre_push_hooks(repo,invoked_hook=invoked_hook);return _a
def _invoke_chained_hook_preserving_basename(ch:Path,hook_cli_args:List[str],stdin_bytes:bytes,repo:str,env:Optional[Dict[str,str]],)->int:
 if ch.name=="pre-push":return subprocess.run([str(ch)]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=env).returncode
 _d=str(ch.parent/"pre-push")
 try:
  with open(ch,"rb")as hf:_f=hf.read(4096)
 except OSError:_f=b""
 if _f.startswith(b"\x7fELF"):return subprocess.run([_d]+list(hook_cli_args),executable=str(ch),input=stdin_bytes,cwd=repo,env=env).returncode
 _b=dict(env if env is not None else os.environ);_b["WB_CHAINED_HOOK_PATH"]=str(ch);_h='__wb_s=$WB_CHAINED_HOOK_PATH; unset WB_CHAINED_HOOK_PATH; . "$__wb_s"'
 if not _f.startswith(b"#!"):return subprocess.run(["/bin/sh","-c",_h,_d]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=_b).returncode
 _j=_f.splitlines()[0][2:].decode("utf-8",errors="surrogateescape").strip();_i=_j.split(None,1);_g=_i[0]if _i else "";_c=_i[1].strip()if len(_i)>1 else "";_a=os.path.basename(_g);prefix_argv:List[str]=[_g]+([_c]if _c else[])
 if _a=="env" and _c:
  _e=shlex.split(_c)if(_c=="-S" or _c.startswith(("-S ","--split-string")))else _c.split()
  while _e and _e[0]in("-S","--split-string"):_e=_e[1:]
  if _e:_a=os.path.basename(_e[0]);prefix_argv=[_g,"-S",*_e]if len(_e)>1 else[_g,_e[0]]
 if _a in("sh","dash","bash","zsh","ksh","ash"):return subprocess.run([*prefix_argv,"-c",_h,_d]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=_b).returncode
 if _a=="python" or _a.startswith("python3"):_k='def _wb():\n import os,sys as _s;p=os.environ.pop("WB_CHAINED_HOOK_PATH");_s.argv=_s.argv[1:];rpp=os.environ.get("PYTHONPATH","");epp=bool(rpp)and("" in rpp.split(os.pathsep));pp={f(x)for x in rpp.split(os.pathsep)if x for f in(os.path.abspath,os.path.realpath)}|({"",os.getcwd(),os.path.abspath(os.getcwd()),os.path.realpath(os.getcwd())}if epp else set());cw={"",os.getcwd(),os.path.abspath(os.getcwd()),os.path.realpath(os.getcwd())}-pp;_s.path[:]=[x for x in _s.path if x not in cw];rp=os.path.realpath(p);getattr(_s.flags,"safe_path",0)or _s.path.insert(0,os.path.dirname(rp));_c=compile(open(rp,"rb").read(),rp,"exec");_d=_s.modules["__main__"].__dict__;_b=__builtins__;_ld=_d.get("__loader__");_d.clear();_d.update({"__name__":"__main__","__file__":rp,"__package__":None,"__spec__":None,"__loader__":_ld,"__cached__":None,"__builtins__":_b});return _c,_d\nexec(*_wb())';return subprocess.run([*prefix_argv,"-c",_k,_d]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=_b).returncode
 if _a=="perl":_l='my $p=delete $ENV{WB_CHAINED_HOOK_PATH}; $0=shift @ARGV; my $r=do $p; die $@ if $@; die $! unless defined $r;';return subprocess.run([*prefix_argv,"-e",_l,_d]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=_b).returncode
 return subprocess.run([str(ch)]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=env).returncode
def run_pre_push_with_chaining(repo:str,hook_cli_args:List[str],stdin_bytes:bytes,invoked_hook:Optional[str]=None,env:Optional[Dict[str,str]]=None,)->Tuple[int,List[str]]:
 _d,_a=evaluate_workbench_pre_push(repo,stdin_bytes,env=env)
 if _d!=0:return _d,_a
 _c,_b=_verify_and_discover_chained_pre_push_hooks(repo,invoked_hook=invoked_hook)
 if _b:_a.append(_b);return 1,_a
 for ch in _c:
  try:
   _e=_invoke_chained_hook_preserving_basename(ch,hook_cli_args,stdin_bytes,repo,env)
   if _e!=0:return _e,_a
  except OSError as exc:_a.append(f"[wb-pre-push] Failed executing chained hook {ch}: {exc}");return 1,_a
 return 0,_a
