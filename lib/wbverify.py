from __future__ import annotations
import contextlib
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any,Callable,Dict,List,Optional,Set,Tuple
try:import fcntl
except ImportError:fcntl=None
import wbconf
NL=chr(10)
HOOK_MARKER="# factorio-workbench-managed-pre-push-v1"
PASSTHROUGH_MARKER="# factorio-workbench-managed-passthrough-v1"
ZERO_OID_RX=re.compile(r"^(?:0{40}|0{64})$")
SHA256_LINE_RX=re.compile(r"^([0-9a-fA-F]{64})(?: [ *]|\s+)(.+)$")
PROTECTED_REFS=("refs/heads/main","refs/heads/master","main","master")
PASSTHROUGH_CLIENT_HOOKS=("applypatch-msg","pre-applypatch","post-applypatch","pre-commit","pre-merge-commit","prepare-commit-msg","commit-msg","post-commit","pre-rebase","post-checkout","post-merge","pre-receive","update","post-receive","post-update","reference-transaction","pre-auto-gc","post-rewrite","sendemail-validate","post-index-change",)
SIGNATURE_SIDECAR_SUFFIXES=(".asc",".sig",".gpg",".pgp",".minisig",".ots",".pem",".crt",".cer",".der",".p7s",".cms",".pub",".dsse",".bundle",)
MAX_GLB_JSON_CHUNK_BYTES=64*1024*1024

def inspect_glb_preview_bytes(data:bytes,strict_glb:bool=False,total_blob_bytes:Optional[int]=None)->Tuple[str,str]:
 """Inspect binary GLB bytes for wb_fast_dev_preview marker.

 Returns (state, detail) where state is 'clean', 'preview', or 'error'.
 Fails closed ('error') on truncated, malformed-JSON, or oversized-JSON glTF 2.0 binaries.
 """
 import struct as _st
 actual_total=len(data)if total_blob_bytes is None else int(total_blob_bytes)
 if len(data)<8 or data[:8]!=b'glTF\x02\x00\x00\x00':
  if strict_glb or(len(data)>=4 and data[:4]==b'glTF' and len(data)>=8 and _st.unpack('<I',data[4:8])[0]==2):
   return('error','not a valid glTF 2.0 binary (.glb header missing or unsupported version)')
  return('clean','')
 if len(data)<12:return('error','truncated glTF 2.0 header (< 12 bytes)')
 ver,declared_tot=_st.unpack('<II',data[4:12])
 if declared_tot!=actual_total:return('error',f'declared glTF total length ({declared_tot}) does not match actual byte size ({actual_total})')
 if actual_total==12:
  return('error','glTF 2.0 binary contains 0 chunks')if strict_glb else('clean','')
 if len(data)<20:return('error','truncated glTF 2.0 header (< 20 bytes)')
 jlen=_st.unpack('<I',data[12:16])[0]
 if ver!=2 or data[16:20]!=b'JSON':return('error','glTF 2.0 first chunk must be JSON')
 if jlen<=0 or 20+jlen>actual_total or declared_tot<20+jlen:return('error',f'invalid or truncated glTF JSON chunk length ({jlen})')
 if jlen>MAX_GLB_JSON_CHUNK_BYTES:return('error',f'glTF JSON chunk ({jlen} bytes) exceeds {MAX_GLB_JSON_CHUNK_BYTES}-byte inspection limit')
 if 20+jlen>len(data):return('error',f'incomplete glTF JSON chunk buffer ({len(data)-20}/{jlen} bytes read)')
 try:doc=json.loads(data[20:20+jlen].decode('utf-8'))
 except(UnicodeDecodeError,ValueError)as exc:return('error',f'malformed glTF JSON chunk: {exc}')
 if not isinstance(doc,dict):return('error','glTF JSON chunk root must be an object')
 extras=doc.get('extras')
 if extras is not None and not isinstance(extras,dict):return('error','glTF root extras must be an object')
 if isinstance(extras,dict)and extras.get('wb_fast_dev_preview')is True:return('preview','contains wb_fast_dev_preview=true preview marker')
 asset=doc.get('asset')
 if asset is not None and not isinstance(asset,dict):return('error','glTF asset header must be an object')
 if isinstance(asset,dict):
  a_ext=asset.get('extras')
  if a_ext is not None and not isinstance(a_ext,dict):return('error','glTF asset.extras must be an object')
  if isinstance(a_ext,dict)and a_ext.get('wb_fast_dev_preview')is True:return('preview','contains wb_fast_dev_preview=true preview marker')
 return('clean','')

def inspect_glb_preview_file(path:str,strict_glb:bool=True)->Tuple[str,str]:
 import struct as _st
 try:
  st=os.lstat(path)
  if stat.S_ISLNK(st.st_mode)or not stat.S_ISREG(st.st_mode):return('error','not a regular non-symlink file')
  fsize=st.st_size
  with open(path,'rb')as f:
   hdr=f.read(20)
   if len(hdr)<8 or hdr[:8]!=b'glTF\x02\x00\x00\x00':
    return('error','not a valid glTF 2.0 binary (.glb)')if strict_glb else('clean','')
   if len(hdr)<20:return('error','truncated glTF 2.0 header (< 20 bytes)')
   ver,declared_tot,jlen=_st.unpack('<III',hdr[4:16])
   if ver!=2 or hdr[16:20]!=b'JSON':return('error','glTF 2.0 first chunk must be JSON')
   if jlen<=0 or 20+jlen>fsize or declared_tot<20+jlen:return('error',f'invalid or truncated glTF JSON chunk length ({jlen})')
   if jlen>MAX_GLB_JSON_CHUNK_BYTES:return('error',f'glTF JSON chunk ({jlen} bytes) exceeds {MAX_GLB_JSON_CHUNK_BYTES}-byte inspection limit')
   jbytes=f.read(jlen)
   if len(jbytes)!=jlen:return('error','short read on glTF JSON chunk')
   return inspect_glb_preview_bytes(hdr+jbytes,strict_glb=strict_glb,total_blob_bytes=fsize)
 except OSError as exc:return('error',f'cannot read GLB file: {exc}')

def glb_bytes_has_preview_marker(data:bytes)->bool:
 state,_=inspect_glb_preview_bytes(data,strict_glb=False)
 return state=='preview'

def glb_file_has_preview_marker(path:str)->bool:
 state,_=inspect_glb_preview_file(path,strict_glb=True)
 return state=='preview'
def is_manifest_filename(basename:str)->Optional[str]:
 a=basename.lower()
 if a.endswith(SIGNATURE_SIDECAR_SUFFIXES):return None
 if basename=="SHA256SUMS" or basename.startswith(("SHA256SUMS.","SHA256SUMS-","SHA256SUMS_")):return "sha256sums"
 if basename.endswith("glb_manifest.json")or basename=="ARCHIVE_MANIFEST.json":return "json_manifest"
 return None
def normalize_manifest_relpath(raw_rel:str)->Optional[str]:
 if not isinstance(raw_rel,str)or "\r" in raw_rel or "\n" in raw_rel:return None
 s=raw_rel
 if not s or "\x00" in s or "\\" in s or s.startswith("/"):return None
 if re.match(r"^[A-Za-z]:",s):return None
 while s.startswith("./"):s=s[2:]
 if not s or s.startswith("/"):return None
 a=s.split("/")
 if any(b in("",".","..")for b in a):return None
 return "/".join(a)
def _no_replace_env():
 a=wbconf.scrub_git_context_env()
 a['GIT_NO_REPLACE_OBJECTS']='1'
 return a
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
def parse_ls_tree_rz(repo:str,rev:str,timeout:float=20.0,deadline_mono:Optional[float]=None,manifests_out:Optional[List[Tuple[str,str,str,str,str,str]]]=None)->Optional[Dict[str,Tuple[str,str,str]]]:
 cap=time.perf_counter()+max(0.001,timeout)
 if deadline_mono is not None:cap=min(cap,deadline_mono)
 if time.perf_counter()>=cap:return None
 proc=None
 tmr=None
 to_f=[False]
 try:
  proc=subprocess.Popen(['git','--no-replace-objects','-C',repo,'ls-tree','--full-tree','-rz',rev],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=_no_replace_env())
  assert proc.stdout is not None
  def _kl()->None:
   to_f[0]=True
   if proc is not None and proc.poll()is None:
    try:proc.kill()
    except OSError:pass
  rem=cap-time.perf_counter()
  if rem<=0.0:proc.kill();return None
  tmr=threading.Timer(rem,_kl)
  tmr.daemon=True
  tmr.start()
  a={}
  buf=bytearray()
  n_rec=0
  fd=proc.stdout.fileno()
  while True:
   if to_f[0]or time.perf_counter()>=cap:proc.kill();return None
   chk=os.read(fd,65536)
   if chk:buf.extend(chk)
   st_i=0
   while True:
    nul_i=buf.find(b'\x00',st_i)
    if nul_i<0:
     if st_i>0:del buf[:st_i]
     break
    b=bytes(buf[st_i:nul_i])
    st_i=nul_i+1
    n_rec+=1
    if(n_rec&63)==0 and(to_f[0]or time.perf_counter()>=cap):proc.kill();return None
    if not b:continue
    d=b.find(b'\t')
    if d<=0:continue
    try:e=b[:d].decode('ascii',errors='strict').split(' ');h=b[d+1:].decode('utf-8',errors='surrogateescape')
    except UnicodeDecodeError:continue
    if len(e)!=3:continue
    i,j,k=e
    a[h]=(i,j,k)
    if manifests_out is not None:
     bn=posixpath.basename(h)
     mk=is_manifest_filename(bn)
     if mk is not None:manifests_out.append((h,bn,mk,i,j,k))
   if not chk:break
  proc.wait(timeout=max(0.01,cap-time.perf_counter()))
  if to_f[0]or proc.returncode!=0 or buf:return None
  return a
 except(OSError,subprocess.SubprocessError):return None
 finally:
  if tmr is not None:tmr.cancel()
  if proc is not None and proc.poll()is None:
   try:proc.kill();proc.wait(timeout=1.0)
   except(OSError,subprocess.SubprocessError):pass
def _hash_blobs_streaming(repo:str,blob_oids:List[str],timeout:float=20.0,deadline_mono:Optional[float]=None,sizes_out:Optional[Dict[str,int]]=None,preview_glb_oids_out:Optional[Set[str]]=None,glb_errors_out:Optional[Dict[str,str]]=None,strict_glb_oids:Optional[Set[str]]=None)->Optional[Dict[str,str]]:
 b=list(dict.fromkeys(m for m in blob_oids if m))
 if not b:return{}
 a=time.perf_counter()+max(0.01,timeout)
 if deadline_mono is not None:a=min(a,deadline_mono)
 c=a-time.perf_counter()
 if c<=0.0:return None
 proc=None
 d=None
 timed_out_flag=[False]
 try:
  proc=subprocess.Popen(["git","--no-replace-objects","-C",repo,"cat-file","--batch"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=_no_replace_env(),)
  assert proc.stdin is not None and proc.stdout is not None
  def _kill_on_deadline()->None:
   timed_out_flag[0]=True
   if proc is not None and proc.poll()is None:
    try:proc.kill()
    except OSError:pass
  d=threading.Timer(max(0.01,a-time.perf_counter()),_kill_on_deadline)
  d.daemon=True
  d.start()
  g={}
  inspect_glbs=(preview_glb_oids_out is not None)or(glb_errors_out is not None)
  for i in b:
   if timed_out_flag[0]or time.perf_counter()>=a:proc.kill();return None
   proc.stdin.write((i+NL).encode("ascii"))
   proc.stdin.flush()
   f=proc.stdout.readline()
   if not f or timed_out_flag[0]:return None
   j=f.decode("ascii",errors="replace").strip().split()
   if len(j)<3 or j[1]!="blob" or not j[2].isdigit():return None
   m=j[0]
   n=int(j[2])
   l=n
   h=hashlib.sha256()
   is_strict_glb=bool(strict_glb_oids and m in strict_glb_oids)
   head_buf=bytearray()if inspect_glbs else None
   head_cap=20
   oversized_err=''
   while n>0:
    if timed_out_flag[0]or time.perf_counter()>=a:proc.kill();return None
    k=proc.stdout.read(min(1024*1024,n))
    if not k:return None
    h.update(k)
    if head_buf is not None and len(head_buf)<head_cap:
     need=head_cap-len(head_buf)
     head_buf.extend(k[:need])
     if head_cap==20 and len(head_buf)>=8:
      if head_buf[:8]!=b'glTF\x02\x00\x00\x00':
       if is_strict_glb:oversized_err='not a valid glTF 2.0 binary (.glb)'
       head_buf=None
      elif len(head_buf)>=12 and l==12:
       import struct as _st
       _ver,_tot=_st.unpack('<II',bytes(head_buf[4:12]))
       if _tot!=12:oversized_err=f'declared glTF total length ({_tot}) does not match actual byte size (12)'
       elif is_strict_glb:oversized_err='glTF 2.0 binary contains 0 chunks'
       head_buf=None
      elif len(head_buf)>=20:
       import struct as _st
       _ver,_tot,_jl=_st.unpack('<III',bytes(head_buf[4:16]))
       if _tot!=l:
        oversized_err=f'declared glTF total length ({_tot}) does not match actual byte size ({l})'
        head_buf=None
       elif head_buf[16:20]!=b'JSON' or _jl<=0 or 20+_jl>l or _tot<20+_jl:
        oversized_err=f'invalid or truncated glTF 2.0 JSON chunk (len={_jl}, blob_bytes={l})'
        head_buf=None
       elif _jl>MAX_GLB_JSON_CHUNK_BYTES:
        oversized_err=f'glTF JSON chunk ({_jl} bytes) exceeds {MAX_GLB_JSON_CHUNK_BYTES}-byte inspection limit'
        head_buf=None
       else:
        head_cap=20+_jl
        if len(k)>need:head_buf.extend(k[need:need+(head_cap-20)])
    n-=len(k)
   proc.stdout.read(1)
   if oversized_err:
    if glb_errors_out is not None:glb_errors_out[m]=oversized_err
   elif head_buf is not None:
    g_st,g_msg=inspect_glb_preview_bytes(bytes(head_buf),strict_glb=is_strict_glb,total_blob_bytes=l)
    if g_st=='preview' and preview_glb_oids_out is not None:preview_glb_oids_out.add(m)
    elif g_st=='error' and glb_errors_out is not None:glb_errors_out[m]=g_msg
   g[m]=h.hexdigest()
   if sizes_out is not None:sizes_out[m]=l
  proc.stdin.close()
  proc.stdin=None
  e=max(0.01,a-time.perf_counter())
  proc.wait(timeout=e)
  return g if(not timed_out_flag[0]and proc.returncode==0)else None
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
MAX_MANIFEST_BLOB_BYTES=8*1024*1024
MAX_TOTAL_MANIFEST_BYTES=32*1024*1024
def _read_blobs_batched(repo:str,blob_oids:List[str],timeout:float=15.0,max_blob_bytes:int=MAX_MANIFEST_BLOB_BYTES,max_total_bytes:int=MAX_TOTAL_MANIFEST_BYTES,deadline_mono:Optional[float]=None,oversized_out:Optional[List[bool]]=None)->Optional[Dict[str,bytes]]:
 b=list(dict.fromkeys(n for n in blob_oids if n))
 if not b:return{}
 a=time.perf_counter()+max(0.001,timeout)
 if deadline_mono is not None:a=min(a,deadline_mono)
 if time.perf_counter()>=a:return None
 proc=None
 timed_out_flag=[False]
 d=None
 try:
  proc=subprocess.Popen(["git","--no-replace-objects","-C",repo,"cat-file","--batch"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=_no_replace_env(),)
  assert proc.stdin is not None and proc.stdout is not None
  def _kill_on_deadline()->None:
   timed_out_flag[0]=True
   if proc is not None and proc.poll()is None:
    try:proc.kill()
    except OSError:pass
  h=a-time.perf_counter()
  if h<=0.0:proc.kill();return None
  d=threading.Timer(h,_kill_on_deadline)
  d.daemon=True
  d.start()
  k={}
  c=0
  for e in b:
   if timed_out_flag[0]or time.perf_counter()>=a:proc.kill();return None
   proc.stdin.write((e+NL).encode("ascii"))
   proc.stdin.flush()
   m=proc.stdout.readline()
   if not m:return None
   f=m.decode("ascii",errors="replace").strip().split()
   if len(f)<3 or f[1]!="blob" or not f[2].isdigit():return None
   n=f[0]
   j=int(f[2])
   if j>max_blob_bytes or(c+j)>max_total_bytes:
    if oversized_out is not None:oversized_out[0]=True
    proc.kill()
    return None
   g=[]
   o=j
   while o>0:
    if timed_out_flag[0]or time.perf_counter()>=a:proc.kill();return None
    i=proc.stdout.read(min(1024*1024,o))
    if not i:return None
    g.append(i)
    o-=len(i)
   proc.stdout.read(1)
   k[n]=b"".join(g)
   c+=j
  proc.stdin.close()
  proc.stdin=None
  proc.wait(timeout=max(0.01,a-time.perf_counter()))
  return k if(not timed_out_flag[0]and proc.returncode==0)else None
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
def verify_committed_tree_manifests(repo:str,rev:str='HEAD',verify_hashes:bool=False,check_disk_hashes:bool=False,timeout:float=20.0,deadline_mono:Optional[float]=None,max_manifest_blob_bytes:int=MAX_MANIFEST_BLOB_BYTES)->Dict[str,Any]:
 ab=_rem_timeout(min(10.0,timeout),deadline_mono)
 if ab is None:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':'','manifests_checked':0,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':['deadline expired before resolving tree OID']}
 a2=resolve_tree_oid(repo,rev,timeout=ab)
 if not a2:return{'ok':False,'timed_out':deadline_mono is not None and time.perf_counter()>=deadline_mono,'transient_error':True,'tree_oid':'','manifests_checked':0,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':[f'cannot resolve tree OID for {rev!r} in {repo}']}
 af=_rem_timeout(timeout,deadline_mono)
 if af is None:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':a2,'manifests_checked':0,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':['deadline expired before git ls-tree']}
 raw_m=[]
 j=parse_ls_tree_rz(repo,a2,timeout=af,deadline_mono=deadline_mono,manifests_out=raw_m)
 if j is None:return{'ok':False,'timed_out':deadline_mono is not None and time.perf_counter()>=deadline_mono,'transient_error':True,'tree_oid':a2,'manifests_checked':0,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':[f'git ls-tree --full-tree -rz {a2} failed in {repo}']}
 o=repo
 if check_disk_hashes:
  ac=_rem_timeout(min(5.0,timeout),deadline_mono)
  if ac is None:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':a2,'manifests_checked':0,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':['deadline expired before resolving worktree toplevel']}
  o=resolve_worktree_toplevel(repo,timeout=ac)or repo
 a=[]
 l=0
 n=0
 t=0
 k=0
 d=[]
 b=[]
 for a0,y,v,ax,an,a8 in sorted(raw_m,key=lambda x:x[0]):
  if deadline_mono is not None and time.perf_counter()>=deadline_mono:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':a2,'manifests_checked':l,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':['deadline expired while scanning tree entries']}
  l+=1
  if ax=='120000':a.append(f"manifest '{a0}' is a symlink (mode 120000); regular committed blob required");continue
  if ax=='160000' or an=='commit':a.append(f"manifest '{a0}' is a gitlink/submodule (mode {ax}); regular committed blob required");continue
  if ax not in('100644','100755')or an!='blob':a.append(f"manifest '{a0}' has unsupported mode/type ({ax} {an})");continue
  d.append((a0,y,v,a8,posixpath.dirname(a0)))
  b.append(a8)
 f={}
 if b:
  ag=_rem_timeout(min(15.0,timeout),deadline_mono)
  if ag is None:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':a2,'manifests_checked':l,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':['deadline expired before reading manifest blobs']}
  ov_f=[False]
  _y=_read_blobs_batched(repo,b,timeout=ag,max_blob_bytes=max_manifest_blob_bytes,deadline_mono=deadline_mono,oversized_out=ov_f)
  if _y is None:
   if ov_f[0]and max_manifest_blob_bytes<MAX_MANIFEST_BLOB_BYTES:return{'ok':False,'timed_out':False,'deferred_oversized':True,'transient_error':True,'tree_oid':a2,'manifests_checked':l,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':['oversized manifest deferred to --deep']}
   return{'ok':False,'timed_out':deadline_mono is not None and time.perf_counter()>=deadline_mono,'transient_error':True,'tree_oid':a2,'manifests_checked':l,'assets_checked':0,'hash_verified_assets':0,'path_only_assets':0,'errors':[f'git cat-file --batch failed reading manifest blobs in {repo}']}
  f=_y
 pending_hash_checks=[]
 for a0,y,v,a8,a5 in d:
  if deadline_mono is not None and time.perf_counter()>=deadline_mono:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':a2,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired while parsing manifests']}
  _u=f.get(a8)
  if _u is None:a.append(f"cannot read committed manifest '{a0}' ({a8[:12]})");continue
  try:z=_u.decode('utf-8')
  except UnicodeDecodeError as exc:a.append(f"manifest '{a0}' is not valid UTF-8: {exc}");continue
  if v=='sha256sums':
   for aq,ad in enumerate(z.splitlines(),1):
    if deadline_mono is not None and(aq&31)==0 and time.perf_counter()>=deadline_mono:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':a2,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired while parsing SHA256SUMS']}
    az=ad.rstrip('\r')
    if not az.strip()or az.lstrip().startswith('#'):continue
    m=SHA256_LINE_RX.match(az)
    if not m:a.append(f'{a0}:{aq}: malformed SHA256SUMS line: {az[:120]!r}');continue
    a6=m.group(1).lower()
    a4=normalize_manifest_relpath(m.group(2))
    if not a4:a.append(f'{a0}:{aq}: invalid or traversal asset path: {m.group(2)[:120]!r}');continue
    r=f'{a5}/{a4}'if a5 else a4
    n+=1
    a3=f'{a0}:{aq}'
    h=_check_regular_blob_entry(j,r,a3,a)
    if h:
     if verify_hashes or check_disk_hashes:pending_hash_checks.append((a3,r,h,a6))
     else:k+=1
  elif v=='json_manifest':
   if y=='ARCHIVE_MANIFEST.json':
    aj,aa,_v=parse_archive_manifest_strict(z,a0,deadline_mono=deadline_mono)
    if _v==['__WB_DEADLINE_EXPIRED__']:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':a2,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired while parsing ARCHIVE_MANIFEST.json']}
    if _v:a.extend(_v);continue
    ay={normalize_manifest_relpath(it.get('path')or it.get('file')or it.get('rel_path')or ''):it.get('bytes')for it in((aj or{}).get('assets')or[])if isinstance(it,dict)and isinstance(it.get('bytes'),int)}
    for b1,(a7,a4,c,a1)in enumerate(aa):
     if deadline_mono is not None and(b1&31)==0 and time.perf_counter()>=deadline_mono:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':a2,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired while checking ARCHIVE_MANIFEST.json assets']}
     r=f'{a5}/{a4}'if a5 else a4
     n+=1
     a3=f'{a0} ({a7})'
     h=_check_regular_blob_entry(j,r,a3,a)
     if h:
      if a1 is not None:
       ak=j[r][0]
       _p=ak=='100755'
       if _p!=a1:a.append(f"{a3}: committed git mode {ak} for '{r}' does not match manifest executable={a1}");continue
       if check_disk_hashes:
        p=o
        w=False
        for q in r.split('/'):
         p=os.path.join(p,q)
         if os.path.islink(p):w=True;break
        i=os.path.join(o,*r.split('/'))
        if not w and os.path.isfile(i)and(bool(os.lstat(i).st_mode&73)!=a1):a.append(f"{a3}: working-tree executable bit for '{r}' does not match manifest executable={a1}");continue
      if verify_hashes or check_disk_hashes:pending_hash_checks.append((a3,r,h,c,ay.get(a4)))
      else:k+=1
    continue
   try:s=json.loads(z,object_pairs_hook=_no_dup_json_pairs)
   except ValueError as exc:a.append(f'{a0}: invalid JSON: {exc}');continue
   if not isinstance(s,dict):a.append(f'{a0}: expected top-level JSON object');continue
   _l=False
   g=[]
   is_glb_m=y.endswith('glb_manifest.json')
   for ai in('files','assets',*(('showcase_assets',)if is_glb_m else())):
    if ai in s:
     x=s[ai]
     if isinstance(x,list):
      _l=True
      for b3,a9 in enumerate(x):g.append((f'{ai}[{b3}]',a9))
     elif is_glb_m and ai in('assets','showcase_assets')and isinstance(x,dict):
      _l=True
      for b3_k,a9 in x.items():
       if not isinstance(b3_k,str)or not b3_k.strip():a.append(f'{a0}: {ai} map contains empty/non-string key {b3_k!r}');continue
       g.append((f'{ai}[{b3_k!r}]',a9))
     else:a.append(f"{a0}: '{ai}' must be a JSON array"+(' or object map'if is_glb_m and ai in('assets','showcase_assets')else ''));_l=True;continue
   if not _l:a.append(f"{a0}: JSON manifest must contain 'files' or 'assets' list");continue
   _h=False
   for b2,(a7,a9)in enumerate(g):
    if deadline_mono is not None and(b2&31)==0 and time.perf_counter()>=deadline_mono:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':a2,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired while parsing JSON manifest']}
    c=None
    _m=False
    a1=None
    b_exp=None
    if isinstance(a9,str):
     if _h:a.append(f'{a0} ({a7}): ARCHIVE_MANIFEST.json entry must be an object with sha256');continue
     al=a9
    elif isinstance(a9,dict):
     al=None
     p_conflict=False
     for pfk in('path','file','rel_path',*(('glb_file',)if is_glb_m else())):
      if pfk in a9:
       pv=a9[pfk]
       npv=normalize_manifest_relpath(pv)if isinstance(pv,str)else None
       if not npv:al=pv;p_conflict=False;break
       if al is not None and al!=npv:a.append(f'{a0} ({a7}): conflicting asset path fields ({al!r} vs {npv!r})');p_conflict=True;break
       al=npv
     if p_conflict:continue
     for bfk in('bytes',*(('glb_bytes',)if is_glb_m else())):
      if bfk in a9:
       bv=a9[bfk]
       if isinstance(bv,bool)or not isinstance(bv,int)or bv<0:a.append(f'{a0} ({a7}): malformed {bfk} value {bv!r} (expected non-negative integer)');b_exp=-1;break
       if b_exp is not None and b_exp!=bv:a.append(f'{a0} ({a7}): conflicting byte fields ({b_exp} vs {bv})');b_exp=-1;break
       b_exp=bv
     if b_exp==-1:continue
     if 'executable' in a9:
      aw=a9['executable']
      if not isinstance(aw,bool):a.append(f'{a0} ({a7}): malformed executable value {aw!r} (expected JSON boolean)');continue
      a1=aw
     if 'sha256' in a9:
      _m=True
      am=a9['sha256']
      if isinstance(am,str)and re.fullmatch('[0-9a-fA-F]{64}',am):c=am.lower()
      else:a.append(f'{a0} ({a7}): malformed sha256 value {am!r} (expected 64 hex chars)');continue
    else:a.append(f'{a0} ({a7}): invalid asset entry {a9!r}');continue
    if _h and(not _m):a.append(f'{a0} ({a7}): ARCHIVE_MANIFEST.json asset entry missing required sha256');continue
    a4=normalize_manifest_relpath(al)if isinstance(al,str)else None
    if not a4:a.append(f'{a0} ({a7}): invalid or traversal asset path {al!r}');continue
    r=f'{a5}/{a4}'if a5 else a4
    if not _h and a5 and(r not in j):
     if a4.startswith(a5+'/')and(a4 in j):r=a4
     else:
      lf_a5=posixpath.basename(a5)
      pr_a5=posixpath.dirname(a5)
      if lf_a5 and a4.startswith(lf_a5+'/'):r=f'{pr_a5}/{a4}'if pr_a5 else a4
    n+=1
    a3=f'{a0} ({a7})'
    h=_check_regular_blob_entry(j,r,a3,a)
    if h:
     if a1 is not None:
      ak=j[r][0]
      _p=ak=='100755'
      if _p!=a1:a.append(f"{a3}: committed git mode {ak} for '{r}' does not match manifest executable={a1}");continue
      if check_disk_hashes:
       p=o
       w=False
       for q in r.split('/'):
        p=os.path.join(p,q)
        if os.path.islink(p):w=True;break
       i=os.path.join(o,*r.split('/'))
       if not w and os.path.isfile(i)and(bool(os.lstat(i).st_mode&73)!=a1):a.append(f"{a3}: working-tree executable bit for '{r}' does not match manifest executable={a1}");continue
     if(c or b_exp is not None)and(verify_hashes or check_disk_hashes):pending_hash_checks.append((a3,r,h,c or '',b_exp))
     elif check_disk_hashes:pending_hash_checks.append((a3,r,h,''))
     else:k+=1
 e={}
 ar={}
 prev_oids:Set[str]=set()
 glb_errs:Dict[str,str]={}
 _q=bool(pending_hash_checks and(verify_hashes or any((not it[3]for it in pending_hash_checks))))
 if _q:
  ah=_rem_timeout(timeout,deadline_mono)
  if ah is None:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':a2,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired before verifying committed asset blob hashes']}
  _z=_hash_blobs_streaming(repo,[it[2]for it in pending_hash_checks if verify_hashes or not it[3]],timeout=ah,deadline_mono=deadline_mono,sizes_out=ar,preview_glb_oids_out=prev_oids if verify_hashes else None,glb_errors_out=glb_errs if verify_hashes else None)
  if _z is None:return{'ok':False,'timed_out':deadline_mono is not None and time.perf_counter()>=deadline_mono,'transient_error':True,'tree_oid':a2,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':[f'streaming git cat-file --batch failed hashing referenced asset blobs in {repo}']}
  e=_z
 for at in pending_hash_checks:
  a3,r,h,a6=at[:4]
  ap=at[4]if len(at)>4 else None
  if deadline_mono is not None and time.perf_counter()>=deadline_mono:return{'ok':False,'timed_out':True,'transient_error':True,'tree_oid':a2,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':['deadline expired while hashing asset files']}
  u=True
  if verify_hashes:
   if h in prev_oids:a.append(f"{a3}: referenced GLB '{r}' contains wb_fast_dev_preview=true preview marker (canonical non-preview export required)");u=False
   elif h in glb_errs and r.lower().endswith('.glb'):a.append(f"{a3}: referenced GLB '{r}' failed preview-marker inspection ({glb_errs[h]})");u=False
   if a6:
    ae=e.get(h)
    if ae is None:a.append(f"{a3}: failed reading committed blob '{r}'");u=False
    elif ae!=a6:a.append(f"{a3}: committed blob SHA-256 mismatch for '{r}' (expected {a6[:12]}..., got {ae[:12]}...)");u=False
   if u and ap is not None and ar.get(h)!=ap:a.append(f"{a3}: committed blob byte count {ar.get(h)} for '{r}' does not match manifest bytes={ap}");u=False
  if check_disk_hashes:
   au=a6 if a6 else e.get(h)or ''
   _s=o
   _o=False
   for ao in r.split('/'):
    _s=os.path.join(_s,ao)
    if os.path.islink(_s):_o=True;break
   _w=os.path.join(o,*r.split('/'))
   if _o or not os.path.isfile(_w):a.append(f"{a3}: working-tree file missing or traverses a symlink: '{r}'");u=False
   elif not au:a.append(f"{a3}: failed reading committed blob SHA-256 for '{r}'");u=False
   else:
    av=_sha256_file(_w)
    if av!=au:a.append(f"{a3}: working-tree SHA-256 mismatch for '{r}' (expected {au[:12]}..., got {(av or 'unreadable')[:12]}...)");u=False
    elif ap is not None and os.lstat(_w).st_size!=ap:a.append(f"{a3}: working-tree byte count for '{r}' does not match manifest bytes={ap}");u=False
  if u:
   if a6:t+=1
   else:k+=1
 return{'ok':len(a)==0,'timed_out':False,'transient_error':False,'tree_oid':a2,'manifests_checked':l,'assets_checked':n,'hash_verified_assets':t,'path_only_assets':k,'errors':a}
def is_vault_common_dir(common_dir:str,cfg:Optional[Dict[str,Any]]=None)->bool:
 if isinstance(cfg,dict)and isinstance(cfg.get("vault_dir"),str)and cfg["vault_dir"].strip():c=cfg["vault_dir"]
 else:c=wbconf.trusted_vault_dir()
 b=os.path.realpath(os.path.expanduser(str(c)))
 e=os.path.realpath(common_dir)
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
def _review_covers_outgoing_push(
    repo: str,
    marker: Dict[str, Any],
    local_oid: str,
    remote_oid: str,
    env: Optional[Dict[str, str]] = None,
) -> bool:
    rec_base = str(marker.get("base_oid") or "").strip()
    rec_target = str(marker.get("target_commit_oid") or "").strip()
    if not rec_base or not rec_target or rec_base == rec_target:
        return False
    if rec_target != local_oid:
        return False
    if ZERO_OID_RX.match(remote_oid):
        if not ZERO_OID_RX.match(rec_base):
            return False
        expected_base = rec_base
    else:
        if rec_base != remote_oid:
            return False
        expected_base = remote_oid

    raw_pv = marker.get("policy_version")
    if isinstance(raw_pv, bool):
        return False
    try:
        policy_version = int(raw_pv) if raw_pv is not None else 1
    except (TypeError, ValueError):
        return False

    eff_env = os.environ if env is None else env
    allow_legacy_v1 = str(eff_env.get("WB_ALLOW_LEGACY_V1_MARKER") or "").strip() == "1"
    if policy_version < 2:
        if not allow_legacy_v1 or policy_version != 1:
            return False
        raw_legacy_inv = marker.get("range_inventory_sha256")
        if raw_legacy_inv is not None and not isinstance(raw_legacy_inv, str):
            return False
        rec_inv = (raw_legacy_inv or "").strip().lower()
        if not rec_inv:
            return True
        if not re.fullmatch(r"[0-9a-f]{64}", rec_inv):
            return False
    else:
        raw_inv = marker.get("range_inventory_sha256")
        if not isinstance(raw_inv, str):
            return False
        rec_inv = raw_inv.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", rec_inv):
            return False

    import wbreview_shard

    try:
        entry_count, live_inv_sha256 = wbreview_shard.compute_range_inventory_digest(
            repo, expected_base, local_oid
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False
    if entry_count <= 0 or not live_inv_sha256:
        return False
    return rec_inv == live_inv_sha256.lower()


def evaluate_workbench_pre_push(repo:str,stdin_bytes:bytes,env:Optional[Dict[str,str]]=None,cfg:Optional[Dict[str,Any]]=None)->Tuple[int,List[str]]:
 i=env if env is not None else os.environ
 j=cfg if cfg is not None else wbconf.load()
 a=[]
 for d in stdin_bytes.split(b'\n'):
  if d.endswith(b'\r'):d=d[: -1]
  if not d:continue
  w=d.split(b' ')
  if len(w)!=4 or any((not p for p in w)):return(1,['[wb-pre-push] BLOCKED push: malformed pre-push stdin record (expected 4 ASCII-space-delimited fields).'])
  l,e,k,f=w
  if len(e)not in(40,64)or len(f)!=len(e)or(not re.fullmatch(b'[0-9a-fA-F]+',e))or(not re.fullmatch(b'[0-9a-fA-F]+',f)):return(1,['[wb-pre-push] BLOCKED push: malformed commit OID in pre-push stdin record (expected matching 40- or 64-hex OIDs).'])
  q=e.decode('ascii').lower()
  n=f.decode('ascii').lower()
  o=k.decode('utf-8',errors='surrogateescape')
  if o in PROTECTED_REFS and ZERO_OID_RX.match(q):return(1,[f'[wb-pre-push] BLOCKED deletion of protected branch {o} (zero local OID).'])
  if ZERO_OID_RX.match(q):continue
  if o in PROTECTED_REFS:a.append((q,o,n))
 if not a:return(0,[])
 g=wbconf.git_common_dir(repo)
 if not g:return(1,[f'[wb-pre-push] BLOCKED protected push in {repo}: failed to resolve git_common_dir (fail-closed).'])
 c=is_vault_common_dir(g,cfg)
 t=float(j.get('review_ttl_minutes')or 45.0)
 m=str(i.get('REVIEW_SKIP')or '').strip()
 b=[]
 u=[]
 for q,o,n in a:
  s=resolve_tree_oid(repo,q)
  if not s:u.append(f'[wb-pre-push] Cannot resolve tree OID for outgoing commit {q[:12]} -> {o}.');continue
  if c:pass
  elif m:b.append(f'[wb-pre-push] REVIEW_SKIP={m!r}: bypassing code-review check for {q[:12]} -> {o} (committed asset manifest verification still enforced).')
  else:
   r=f'EMPTY..{q[:12]}'if ZERO_OID_RX.match(n)else f'{n[:12]}..{q[:12]}'
   v=wbconf.load_authorizing_code_review(g,s,ttl_minutes=t)
   if v is None:u.append(f"[wb-pre-push] BLOCKED push of {q[:12]} (tree {s[:12]}) -> {o}: no fresh authorizing `cross-review --kind code` marker found within {int(t)}m.\n  Run: cross-review --kind code --goal '...' --repo . --diff {r}\n  (Or prefix trivial one-line/offline pushes with REVIEW_SKIP='<reason>'.)")
   elif not _review_covers_outgoing_push(repo,v,q,n,env=i):u.append(f"[wb-pre-push] BLOCKED push of {q[:12]} -> {o}: recorded review marker (base {str(v.get('base_oid',''))[:12]}, policy v{v.get('policy_version', 1)}) does not cover remote tip {n[:12]} or range inventory changed.\n  Re-run against the full outgoing range: cross-review --kind code --goal '...' --repo . --diff {r}")
  h=verify_committed_tree_manifests(repo,rev=q,verify_hashes=True,check_disk_hashes=False)
  if not h['ok']:
   u.append(f'[wb-pre-push] BLOCKED push of {q[:12]} -> {o}: committed-tree asset manifest integrity failed (NEVER bypassed by REVIEW_SKIP):')
   for x in h['errors']:u.append(f'  - {x}')
 if u:return(1,b+u)
 return(0,b)
_UNSET=object()
def _no_dup_json_pairs(pairs):
 a={}
 for c,b in pairs:
  if c in a:raise ValueError(f'duplicate JSON key {c!r}')
  a[c]=b
 return a
def parse_archive_manifest_strict(text:str,ctx_label:str="ARCHIVE_MANIFEST.json",deadline_mono:Optional[float]=None)->Tuple[Optional[Dict[str,Any]],List[Tuple[str,str,str,Optional[bool]]],List[str]]:
 e=[]
 try:doc=json.loads(text,object_pairs_hook=_no_dup_json_pairs)
 except ValueError as exc:return None,[],[f"{ctx_label}: invalid JSON: {exc}"]
 if not isinstance(doc,dict):return None,[],[f"{ctx_label}: expected top-level JSON object"]
 if "files" in doc and not isinstance(doc["files"],list):e.append(f"{ctx_label}: 'files' must be a JSON array")
 assets=doc.get("assets")
 if not isinstance(assets,list)or len(assets)==0:e.append(f"{ctx_label}: ARCHIVE_MANIFEST.json must contain a non-empty 'assets' array with sha256 digests");return None,[],e
 if "file_count" in doc and "total_files" in doc and doc["file_count"]!=doc["total_files"]:e.append(f"{ctx_label}: inconsistent 'file_count' ({doc['file_count']!r}) vs 'total_files' ({doc['total_files']!r})")
 for n in("total_files","file_count"):
  if n in doc:
   s=doc[n]
   if not isinstance(s,int)or isinstance(s,bool)or s!=len(assets):e.append(f"{ctx_label}: '{n}' ({s!r}) does not match assets count ({len(assets)})")
 g=None
 if "total_bytes" in doc:
  p=doc["total_bytes"]
  if not isinstance(p,int)or isinstance(p,bool)or p<0:e.append(f"{ctx_label}: invalid 'total_bytes' ({p!r})")
  else:g=p
 if "files" in doc and isinstance(doc["files"],list):
  norm_files=[normalize_manifest_relpath(x)if isinstance(x,str)else None for x in doc["files"]]
  d=[normalize_manifest_relpath(a.get("path")if isinstance(a,dict)and isinstance(a.get("path"),str)else "")for a in assets]
  if any(nf is None for nf in norm_files)or norm_files!=d:return None,[],[f"{ctx_label}: ARCHIVE_MANIFEST.json 'files' list does not match 'assets' paths"]
 h=[]
 m=set()
 r=0
 j=True
 for t,b in enumerate(assets):
  if deadline_mono is not None and(t&31)==0 and time.perf_counter()>=deadline_mono:return None,[],['__WB_DEADLINE_EXPIRED__']
  k=f"assets[{t}]"
  if not isinstance(b,dict):e.append(f"{ctx_label} ({k}): ARCHIVE_MANIFEST.json entry must be an object with sha256");continue
  l=b.get("path")if "path" in b else(b.get("file")if "file" in b else b.get("rel_path"))
  f=None
  if "executable" in b:
   o=b["executable"]
   if not isinstance(o,bool):e.append(f"{ctx_label} ({k}): malformed executable value {o!r} (expected JSON boolean)");continue
   f=o
  if "bytes" in b:
   q=b["bytes"]
   if not isinstance(q,int)or isinstance(q,bool)or q<0:e.append(f"{ctx_label} ({k}): malformed bytes value {q!r} (expected non-negative integer)");continue
   r+=q
  else:j=False
  if "sha256" not in b:e.append(f"{ctx_label} ({k}): ARCHIVE_MANIFEST.json asset entry missing required sha256");continue
  i=b["sha256"]
  if not(isinstance(i,str)and re.fullmatch(r"[0-9a-fA-F]{64}",i)):e.append(f"{ctx_label} ({k}): malformed sha256 value {i!r} (expected 64 hex chars)");continue
  c=normalize_manifest_relpath(l)if isinstance(l,str)else None
  if not c:e.append(f"{ctx_label} ({k}): invalid or traversal asset path {l!r}");continue
  if c in m:e.append(f"{ctx_label} ({k}): duplicate asset path {c!r}");continue
  m.add(c)
  h.append((k,c,i.lower(),f))
 if g is not None and j and not e and r!=g:e.append(f"{ctx_label}: 'total_bytes' ({g}) does not match sum of asset bytes ({r})")
 return(doc if not e else None),h,e
NON_PASSTHROUGH_SPECIAL_HOOKS=("push-to-checkout","proc-receive","fsmonitor-watchman")
def _reject_control_chars_in_hook_spec(val,field_name):
 if any((ch in val for ch in('\r','\n','\x00'))):raise ValueError(f'refused CR/LF/NUL control character in {field_name}')
def _unescape_git_cfg_val(raw_v:str)->str:
 c=[]
 b=False
 i=0
 n=len(raw_v)
 a=0
 while i<n:
  ch=raw_v[i]
  if not b and ch in('#',';'):break
  if ch=='"':b=not b;a=len(c);i+=1;continue
  if ch=='\\' and i+1<n:
   nx=raw_v[i+1]
   c.append({'n':'\n','t':'\t','b':'\b','\\':'\\','"':'"'}.get(nx,nx))
   a=len(c)
   i+=2
   continue
  c.append(ch)
  i+=1
 d=''.join(c)
 return d[:a]+d[a:].rstrip()
def _parse_local_git_config_hooks_path(config_file):
 if not os.path.isfile(config_file):return(None,False)
 b=''
 d=False
 c=None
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
     k,v=s.split('=',1)
     e=k.strip().lower()
     a=_unescape_git_cfg_val(v.lstrip())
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
    a=ln[7:].strip()
    gd=a if os.path.isabs(a)else os.path.join(repo_dir,a)
    cf=os.path.join(gd,'commondir')
    cd=os.path.join(gd,Path(cf).read_text(encoding='utf-8',errors='replace').strip())if os.path.isfile(cf)else gd
    if os.path.isfile(os.path.join(cd,'HEAD'))and os.path.isdir(os.path.join(cd,'objects')):return os.path.realpath(cd)
 except(OSError,IndexError):pass
 return wbconf.git_common_dir(repo_dir,timeout=timeout)if timeout>0 else None
def inspect_repo_local_hooks_fast(repo:str|Path,common_dir:Optional[str]=None,timeout:float=0.25)->Dict[str,Any]:
 e=os.path.abspath(os.path.expanduser(str(repo)))
 h=common_dir or _fast_common_dir_local(e,timeout)
 if not h:return{'indeterminate':os.path.lexists(os.path.join(e,'.git')),'ungated_hooks_dir':'','shadowed_special_hooks':[]}
 i=os.path.realpath(h)
 g=Path(i)/'hooks'
 f,j=_parse_local_git_config_hooks_path(os.path.join(i,'config'))
 n=Path(e)/'.git'
 if n.is_file():
  try:
   A=n.read_text(encoding='utf-8',errors='replace').splitlines()[0].strip()
   if A.startswith('gitdir:'):
    u=A[7:].strip()
    v=Path(u)if os.path.isabs(u)else(Path(e)/u)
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
  l='' if _is_active_managed_pre_push(b/'pre-push')else str(b)
  a=[]
  if not m and os.path.realpath(b)!=os.path.realpath(g):
   for c in NON_PASSTHROUGH_SPECIAL_HOOKS:
    d=g/c
    if d.is_file()and os.access(d,os.X_OK):a.append(c)
  return{'indeterminate':False,'ungated_hooks_dir':l,'shadowed_special_hooks':a}
 if m:
  w=Path(os.path.expanduser('~'))
  o=Path(os.path.expanduser(os.environ.get('XDG_CONFIG_HOME')or str(w/'.config')))
  p=None
  q=False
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
     rg=subprocess.run(['git','config','--file',str(z),'--includes','--get-all','core.hooksPath'],capture_output=True,text=True,env=x,timeout=timeout)
     y=[ln.strip()for ln in(rg.stdout or '').splitlines()if ln.strip()]
     if rg.returncode==0 and y:p=y[-1]
    except subprocess.TimeoutExpired:return{'indeterminate':True,'ungated_hooks_dir':'','shadowed_special_hooks':[]}
    except(OSError,subprocess.SubprocessError):pass
  s=g
  if p:
   t=os.path.expanduser(p)
   s=Path(t)if os.path.isabs(t)else(Path(e)/t)
  l='' if _is_active_managed_pre_push(s/'pre-push')else str(s)
  return{'indeterminate':False,'ungated_hooks_dir':l,'shadowed_special_hooks':[]}
 a=[]
 for c in NON_PASSTHROUGH_SPECIAL_HOOKS:
  d=g/c
  if d.is_file()and os.access(d,os.X_OK):a.append(c)
 return{'indeterminate':False,'ungated_hooks_dir':'','shadowed_special_hooks':a}
def find_shadowed_special_local_hooks(repo:str|Path)->List[str]:return list(inspect_repo_local_hooks_fast(repo).get("shadowed_special_hooks")or[])
_HOOKS_DIR_LOCKS_GUARD=threading.Lock()
_HOOKS_DIR_PROCESS_LOCKS:Dict[str,threading.RLock]={};_HOOKS_DIR_LOCAL=threading.local()
@contextlib.contextmanager
def _hold_hooks_dir_lock(hooks_dir:Path):
 d=os.path.realpath(str(hooks_dir))
 with _HOOKS_DIR_LOCKS_GUARD:
  f=_HOOKS_DIR_PROCESS_LOCKS.get(d)
  if f is None:f=threading.RLock();_HOOKS_DIR_PROCESS_LOCKS[d]=f
 a=getattr(_HOOKS_DIR_LOCAL,"depths",None)
 if a is None:a={};_HOOKS_DIR_LOCAL.depths=a
 with f:
  g=a.get(d,0)
  if g>0:
   a[d]=g+1
   try:yield
   finally:a[d]=g
   return
  b=Path(wbconf.state_dir("git-hooks"))/"dir-locks"
  b.mkdir(parents=True,exist_ok=True)
  e=hashlib.sha256(d.encode("utf-8",errors="surrogateescape")).hexdigest()[:32]
  c=b/f"{e}.lock"
  fd=os.open(str(c),os.O_RDWR|os.O_CREAT|getattr(os,"O_NOFOLLOW",0),0o600)
  a[d]=1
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
  import ctypes as _ctypes
  import platform as _platform
  if _platform.system()=='Linux':
   b=_platform.machine()
   c=316 if b in('x86_64','amd64')else 276 if b in('aarch64','arm64')else 0
   if c:
    e=_ctypes.CDLL(None,use_errno=True)
    _ctypes.set_errno(0)
    a=_ctypes.c_int(dir_fd if dir_fd is not None else-100)
    f=src_name if dir_fd is not None else str(hooks_dir/src_name)
    g=dst_name if dir_fd is not None else str(hooks_dir/dst_name)
    h=e.syscall(_ctypes.c_long(c),a,_ctypes.c_char_p(os.fsencode(f)),a,_ctypes.c_char_p(os.fsencode(g)),_ctypes.c_uint(1))
    if h==0:return
    d=_ctypes.get_errno()or 17
    raise OSError(d,os.strerror(d))
  raise
def _is_valid_chained_backup_name(name):
 if name=='pre-push.wb-chained':return True
 if name.startswith('pre-push.wb-chained.'):a=name[len('pre-push.wb-chained.'):];return bool(a.isdigit()and(not a.startswith('0'))and(int(a)>=2))
 return False
_REPO_HOOKS_RLOCK=threading.RLock()
_REPO_HOOKS_LOCAL=threading.local()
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
  a=Path(wbconf.state_dir("git-hooks"))/".repo-installs.lock"
  fd=os.open(str(a),os.O_RDWR|os.O_CREAT|getattr(os,"O_NOFOLLOW",0),0o600)
  _REPO_HOOKS_LOCAL.depth=1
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
 a=os.path.realpath(str(repo_or_git_dir))
 d=wbconf.git_common_dir(a)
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
 e=chained_backup if chained_backup else 'none'
 c=os.path.realpath(worktree_git_dir)if worktree_git_dir else ''
 with _hold_repo_hooks_lock():
  f=_repo_hooks_registry_path()
  d=_load_repo_hooks_registry_strict(f)
  i,g=_canonical_repo_and_git_dir(repo)
  j=os.path.realpath(str(hooks_dir))
  l=c or g or i
  k=False
  for b in d:
   m=b.get('worktree_git_dir')or b.get('git_dir')or b.get('repo')
   if m==l and b.get('hooks_dir')==j:
    h=False
    if b.get('chained_backup')!=e:b['chained_backup']=e;h=True
    if c and b.get('worktree_git_dir')!=c:b['worktree_git_dir']=c;h=True
    if h:wbconf.atomic_write_json(f,d,fsync_parent=True)
    k=True
    break
  if not k:
   a={'repo':i,'hooks_dir':j,'chained_backup':e}
   if g:a['git_dir']=g
   if c:a['worktree_git_dir']=c
   d.append(a)
   wbconf.atomic_write_json(f,d,fsync_parent=True)
def _unrecord_repo_hook_install_unlocked(repo,hooks_dir,worktree_git_dir=''):
 a=_repo_hooks_registry_path()
 if not a.exists()and(not a.is_symlink()):return
 f=_load_repo_hooks_registry_strict(a)
 h,i=_canonical_repo_and_git_dir(repo)
 g=os.path.realpath(str(hooks_dir))
 c=os.path.realpath(worktree_git_dir)if worktree_git_dir else ''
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
  l=_repo_hooks_registry_path()
  w=_load_repo_hooks_registry_strict(l)
  f=[]
  for e in w:
   rp_s=str(e.get('repo')or '')
   gd_s=str(e.get('git_dir')or '')
   hd_p=Path(str(e['hooks_dir']))
   if not gd_s and hd_p.name=='hooks' and(hd_p.parent/'HEAD').is_file():gd_s=str(hd_p.parent)
   f.append((rp_s,gd_s,hd_p,True,e))
  loaded=cfg if cfg is not None else wbconf.load()
  ad=Path(os.path.expanduser('~'))
  a5=Path(os.path.expanduser(str(loaded.get('code_dir')or '~/code')))
  a0=Path(os.path.expanduser(str(loaded.get('vault_dir')or '~/vault')))
  st_gh=state_entry
  if st_gh is None:
   ab=Path(os.path.expanduser('~/.local/share/factorio-workbench/install-state.json'))
   if ab.is_file()and(not ab.is_symlink()):
    try:
     y=json.loads(ab.read_text(encoding='utf-8'))
     if isinstance(y,dict)and isinstance(y.get('git_hooks'),dict):st_gh=y['git_hooks']
    except(OSError,ValueError):pass
  o=[a5,ad/'orca'/'workspaces',a0,*[Path(os.path.expanduser(str(r)))for r in(loaded.get('extra_repo_roots')or())if r]]
  for ac in(os.environ.get('WB_EXTRA_REPO_ROOTS')or '').split(os.pathsep):
   if ac.strip():o.append(Path(os.path.expanduser(ac.strip())))
  a1,_=wbconf.discover_git_repos(o,include_bare=True)
  a6=[Path(os.path.expanduser(str(x)))for x in((st_gh or{}).get('repos')or[])if isinstance(x,str)and x]
  g=[]
  i=set()
  for p in[*a1,*a6]:
   if not p.exists():continue
   af=_fast_common_dir_local(str(p),1.0)or wbconf.git_common_dir(str(p),timeout=2.0)
   if af:
    a2=os.path.realpath(af)
    if a2 not in i:i.add(a2);g.append((str(p),Path(a2)))
  for z in((st_gh or{}).get('admin_dirs')or[]):
   if isinstance(z,str)and z and os.path.isdir(z):
    a2=os.path.realpath(z)
    if a2 not in i:i.add(a2);g.append((a2,Path(a2)))
  for a3,t in g:
   ag=str(t)
   for a7 in('hooks','wb-hooks'):
    j=t/a7
    if not j.is_symlink()and(_is_our_managed_hook(j/'pre-push')or(j/'.wb-preserved-hookspath.json').is_file()):f.append((a3,ag,j,False,{}))
   u=t/'worktrees'
   if u.is_dir()and(not u.is_symlink()):
    for q in sorted(u.iterdir()):
     if q.is_dir()and(not q.is_symlink()):
      s=q/'wb-hooks'
      if not s.is_symlink()and(_is_our_managed_hook(s/'pre-push')or(s/'.wb-preserved-hookspath.json').is_file()):f.append((a3,ag,s,False,{'worktree_git_dir':str(q.resolve())}))
  def _build_complete_registry_record(rp_s:str,gd_s:str,hd_p:Path,wt_gd_s:str,raw_e:Dict[str,str])->Dict[str,str]:
   a={'repo':os.path.realpath(rp_s or gd_s or wt_gd_s),'hooks_dir':os.path.realpath(str(hd_p)),'chained_backup':str(raw_e.get('chained_backup')or 'none')}
   if gd_s:a['git_dir']=os.path.realpath(gd_s)
   if wt_gd_s:a['worktree_git_dir']=os.path.realpath(wt_gd_s)
   return a
  ah=set()
  d=[]
  b=[]
  for rp,gd,hd,n,c in f:
   a=str(c.get('worktree_git_dir')or '')
   k=a if a and os.path.isdir(a)else gd if gd and os.path.isdir(gd)else rp
   ai=(os.path.abspath(a or k or rp),os.path.abspath(str(hd)))
   if ai in ah:continue
   ah.add(ai)
   if a and(not os.path.exists(a)):
    if gd and os.path.isdir(gd)and(Path(gd)/'HEAD').is_file():
     if hd.is_dir():
      try:
       a8=os.path.realpath(gd)
       v=os.path.realpath(a)
       a4=_is_git_admin_managed_hooks_dir(a8,hd,wt_git_dir=v)
       h=False
       if not a4 and l.is_file()and(not l.is_symlink()):
        a9=os.path.realpath(hd)
        for ae in _load_repo_hooks_registry_strict(l):
         if ae.get('hooks_dir')!=a9:continue
         m=ae.get('worktree_git_dir')or ae.get('git_dir')or ae.get('repo')or ''
         if m and m!=v:h=True;break
       if not h:uninstall_pre_push_hook_at(hd,recorded_chained=c.get('chained_backup'))
       _unrecord_repo_hook_install_unlocked(rp or gd,hd,worktree_git_dir=a)
      except(OSError,RuntimeError)as exc:d.append(f'{a}: {exc}');b.append(_build_complete_registry_record(rp,gd,hd,a,c))
     continue
    if n:d.append(f'{a}: tracked worktree repository unavailable ({gd})');b.append(_build_complete_registry_record(rp,gd,hd,a,c))
    continue
   if not k or not os.path.isdir(k)or(not hd.is_dir()):
    if n:d.append(f'{a or rp or gd}: tracked repository or hooks directory unavailable ({hd})');b.append(_build_complete_registry_record(rp,gd,hd,a,c))
    continue
   try:aa=c.get('chained_backup')if n else None;uninstall_repo_pre_push_hook(k,hd,dry=False,_registry_locked=True,recorded_chained=aa,worktree_git_dir=a)
   except RuntimeError as exc:d.append(f'{k}: {exc}');b.append(_build_complete_registry_record(rp or k,gd,hd,a,c))
  if b:wbconf.atomic_write_json(l,b,fsync_parent=True)
  elif l.is_file():l.unlink(missing_ok=True)
  if d:raise RuntimeError('failed restoring repository Git hooks: '+'; '.join(d))
def _external_dir_passthrough_script(ext_hooks_spec,hook_name):
 _reject_control_chars_in_hook_spec(ext_hooks_spec,'external hooks directory')
 _reject_control_chars_in_hook_spec(hook_name,'hook name')
 d=os.path.expanduser(ext_hooks_spec)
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
 b=f".{name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
 d=os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0)
 a=os.open(b,d,0o600,dir_fd=dir_fd)
 c=False
 try:
  try:os.fchmod(a,0o600);wbconf.write_all_bytes(a,data);os.fsync(a);os.fchmod(a,mode)
  finally:os.close(a)
  if check_sim_fail and os.environ.get("WB_SIMULATE_HOOK_WRITE_FAIL")=="1":raise OSError("Simulated pre-push wrapper staging failure")
  os.replace(b,name,src_dir_fd=dir_fd,dst_dir_fd=dir_fd)
  c=True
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
   v=NL.join(['#!/bin/sh',HOOK_MARKER,f'exec {shlex.quote(z)} run "$@"',''])
   return h==v
  if i[2:]!=['run','--invoked-hook','$0','--','$@']:return False
  a=None
  g=None
  d=None
  e=''
  m=''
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
    q=os.path.basename(k[0])
    r=os.path.dirname(k[0])
    if q in PASSTHROUGH_CLIENT_HOOKS and r:return h==_external_dir_passthrough_script(r,q)
  elif len(b)>=7 and b[2]=='top=$(git rev-parse --show-toplevel 2>/dev/null || pwd)' and b[3].startswith('ext_hook="$top"/'):
   try:l=shlex.split(b[3][len('ext_hook="$top"/'):])
   except ValueError:return False
   if len(l)==1 and l[0]:
    s=os.path.basename(l[0])
    t=os.path.dirname(l[0])
    if s in PASSTHROUGH_CLIENT_HOOKS and t:return h==_external_dir_passthrough_script(t,s)
  return False
 return False
def _is_modified_managed_hook_bytes(raw_b):
 b=raw_b[:256].decode('utf-8',errors='replace').replace('\r\n','\n')
 a=b.split('\n')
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
 c=os.path.join(common_real,'worktrees')
 d=os.path.dirname(a)
 if os.path.basename(a)=='wb-hooks' and os.path.dirname(d)==c:return True
 return False
def _is_hooks_dir_registered_for_repo(common_real,rp_real,hooks_dir,wt_git_dir='',_locked=False):
 a=_repo_hooks_registry_path()
 if not a.exists()and(not a.is_symlink()):return False
 if _locked:b=_load_repo_hooks_registry_strict(a)
 else:
  with _hold_repo_hooks_lock():b=_load_repo_hooks_registry_strict(a)
 c=os.path.realpath(hooks_dir)
 g=os.path.realpath(wt_git_dir)if wt_git_dir else ''
 d={k for k in(common_real,rp_real,g)if k}
 for e in b:
  if e.get('hooks_dir')!=c:continue
  f={e.get('git_dir')or '',e.get('repo')or '',e.get('worktree_git_dir')or ''}
  if f&d:return True
 return False
def _load_verified_admin_preserved_meta(repo,hooks_dir,wt_git_dir='',_registry_locked=False,require_owned=True):
 d,b=_canonical_repo_and_git_dir(repo)
 if not b or not _is_git_admin_managed_hooks_dir(b,hooks_dir,wt_git_dir=wt_git_dir):return None
 g=hooks_dir/'.wb-preserved-hookspath.json'
 if not g.is_file()or g.is_symlink():return None
 if require_owned:
  e=_is_our_managed_hook(hooks_dir/'pre-push')
  f=_is_hooks_dir_registered_for_repo(b,d,hooks_dir,wt_git_dir=wt_git_dir,_locked=_registry_locked)
  if not e and(not f):return None
 try:a=json.loads(g.read_text(encoding='utf-8'))
 except(OSError,ValueError)as exc:raise RuntimeError(f'cannot read {g}: {exc}')from exc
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
 rp=os.path.abspath(os.path.expanduser(str(repo)))
 b5=wbconf.git_common_dir(rp)
 if not b5:raise RuntimeError(f"not a Git repository: {repo}")
 m=wbconf.scrub_git_context_env(_no_replace_env())
 w=""
 try:
  r_raw_hp=subprocess.run(["git","-C",rp,"config","-z","--includes","--get-all","core.hooksPath"],capture_output=True,text=False,env=m,timeout=5,)
  if r_raw_hp.returncode not in(0,1):raise RuntimeError(f"git config core.hooksPath lookup failed in {rp}: " f"{(r_raw_hp.stderr or b'').decode('utf-8',errors='replace').strip()}")
  if r_raw_hp.returncode==0 and r_raw_hp.stdout:
   ak=[b.decode("utf-8",errors="surrogateescape")for b in r_raw_hp.stdout.split(b"\x00")if b]
   for hv in ak:
    if any(c in hv for c in("\r","\n","\x00")):raise RuntimeError(f"refused core.hooksPath containing CR/LF/NUL control characters in {rp}")
   if ak:w=ak[-1]
 except RuntimeError:raise
 except(OSError,subprocess.SubprocessError)as exc:raise RuntimeError(f"git config core.hooksPath lookup failed in {rp}: {exc}")from exc
 hooks_dir=resolve_effective_hooks_dir(rp,ignore_dir=ignore_global_dir)
 if hooks_dir is None:raise RuntimeError(f"not a Git repository: {repo}")
 real_hd=os.path.realpath(hooks_dir)
 a0=os.path.realpath(b5)
 ao=resolve_worktree_toplevel(rp)
 aa=os.path.realpath(ao)if ao else ""
 v="--local"
 try:
  r_sc=subprocess.run(["git","-C",rp,"config","-z","--includes","--show-scope","--get-all","core.hooksPath"],capture_output=True,text=False,env=m,timeout=5,)
  if r_sc.returncode==0 and r_sc.stdout:
   al=[b.decode("utf-8",errors="surrogateescape")for b in r_sc.stdout.split(b"\x00")if b]
   for bh in range(len(al)-2,-1,-2):
    bi=os.path.expanduser(al[bh+1])
    if ignore_global_dir is not None and os.path.isabs(bi)and os.path.realpath(bi)==os.path.realpath(ignore_global_dir):continue
    if al[bh].strip().lower()=="worktree":v="--worktree"
    break
 except(OSError,subprocess.SubprocessError):pass
 k=_resolve_repo_worktree_gitdir(rp,m)if v=="--worktree" else ""
 a7=Path(k)if k else Path(a0)
 d=a7/"wb-hooks"
 if a7.is_symlink()or d.is_symlink():raise RuntimeError(f"refused symlinked Git hooks dispatcher path: {d}")
 if os.path.lexists(d)and not d.is_dir():raise RuntimeError(f"refused non-directory Git hooks dispatcher path: {d}")
 all_wt_roots,aw=_list_all_worktree_roots(rp,m,fallback_top=aa)
 a5=(real_hd==a0 or real_hd.startswith(a0+os.sep)or bool(k and(real_hd==os.path.realpath(k)or real_hd.startswith(os.path.realpath(k)+os.sep))))
 if not a5 and not aw:raise RuntimeError(f"cannot enumerate linked Git worktrees in {rp} to classify core.hooksPath ({hooks_dir}); refusing non-admin hook modification")
 a9=bool(not a5 and any(real_hd==wtr or real_hd.startswith(wtr+os.sep)for wtr in all_wt_roots))
 i=""
 if not a9 and real_hd==os.path.realpath(d)and not hooks_dir.is_symlink():
  ax=_load_verified_admin_preserved_meta(rp,hooks_dir,wt_git_dir=k)
  if(isinstance(ax,dict)and isinstance(ax.get("external_source_hooks_dir"),str)and ax["external_source_hooks_dir"]and ax.get("config_scope")in(None,v)):i=ax["external_source_hooks_dir"]
 p=bool(not i and is_inherited_global_hooks_dir(rp,hooks_dir))
 ah=bool(real_hd==os.path.realpath(Path(a0)/"hooks")and _is_our_managed_hook(hooks_dir/"pre-push"))
 b3=bool(force_admin_dispatcher and not i and not ah and real_hd!=os.path.realpath(d))
 ai=bool(p or b3 or(real_hd==os.path.realpath(Path(a0)/"hooks")and(not _is_our_managed_hook(hooks_dir/"pre-push"))and(not any((hooks_dir/sp_h).is_file()and os.access(hooks_dir/sp_h,os.X_OK)for sp_h in NON_PASSTHROUGH_SPECIAL_HOOKS))))
 if not a9 and not i and not ai:
  at=_is_our_managed_hook(hooks_dir/"pre-push")
  ap=install_pre_push_hook_at(hooks_dir,pre_push_bin,dry=dry)
  if not dry and not p:
   b6=Path(ap["chained"]).name if ap.get("chained")else "none"
   try:record_repo_hook_install(rp,hooks_dir,chained_backup=b6,worktree_git_dir=k)
   except(OSError,RuntimeError):
    if not at:uninstall_pre_push_hook_at(hooks_dir,recorded_chained=b6)
    raise
  return ap
 ext_hooks_dir=hooks_dir if i else(a7/"wb-hooks")
 if i:ext_src_spec=i
 elif p and os.path.realpath(hooks_dir)==os.path.realpath(managed_git_hooks_dir()):ext_src_spec=str(Path(a0)/"hooks")
 elif not p and w and not os.path.isabs(os.path.expanduser(w)):ext_src_spec=w
 else:ext_src_spec=str(hooks_dir)
 if any(c in ext_src_spec for c in("\r","\n","\x00"))or any(c in pre_push_bin for c in("\r","\n","\x00")):raise RuntimeError(f"refused hook specification containing CR/LF/NUL control characters in {rp}")
 x=os.path.expanduser(ext_src_spec)
 u=Path(x)if os.path.isabs(x)else((Path(aa)/x)if aa else hooks_dir)
 if u.is_dir():
  for sp_h in NON_PASSTHROUGH_SPECIAL_HOOKS:
   bn=u/sp_h
   if bn.is_file()and os.access(bn,os.X_OK):raise RuntimeError(f"refusing external dispatcher for worktree hooks directory {u} containing executable special hook " f"{sp_h!r} (presence/absence alters native Git special-hook semantics)")
 a8=ext_hooks_dir/".wb-preserved-hookspath.json"
 a3=u/"pre-push"
 y=str(a3)if(a3.is_file()and not _is_our_managed_hook(a3))else ""
 if dry:return{"hook":str(ext_hooks_dir/"pre-push"),"chained":y,"preserved":False}
 if ext_hooks_dir.is_symlink()or(os.path.lexists(ext_hooks_dir)and not ext_hooks_dir.is_dir()):raise RuntimeError(f"refused symlinked or non-directory Git hooks dispatcher path: {ext_hooks_dir}")
 z=_hold_hooks_dir_lock(ext_hooks_dir)
 z.__enter__()
 try:
  if ext_hooks_dir.is_symlink()or(os.path.lexists(ext_hooks_dir)and not ext_hooks_dir.is_dir()):raise RuntimeError(f"refused symlinked or non-directory Git hooks dispatcher path: {ext_hooks_dir}")
  s=_git_config_get_strict(["git","-C",rp,"config",v,"--get","core.hooksPath"],m,)or None
  t=s
  e=v
  j=k
  q=_load_verified_admin_preserved_meta(rp,ext_hooks_dir,wt_git_dir=k)
  if isinstance(q,dict):
   if "previous_local_hooks_path" in q:t=q["previous_local_hooks_path"]
   if isinstance(q.get("config_scope"),str)and q["config_scope"]in("--local","--worktree"):e=q["config_scope"]
   if isinstance(q.get("worktree_git_dir"),str)and q["worktree_git_dir"]:j=q["worktree_git_dir"]
  created_ext_dir=not os.path.lexists(ext_hooks_dir)
  if created_ext_dir:
   try:os.mkdir(ext_hooks_dir,0o755)
   except FileExistsError:created_ext_dir=False
  am=os.O_RDONLY|getattr(os,"O_DIRECTORY",0)|getattr(os,"O_NOFOLLOW",0)
  try:ext_dir_fd=os.open(str(ext_hooks_dir),am)
  except OSError as exc:raise RuntimeError(f"refused opening Git hooks dispatcher directory {ext_hooks_dir}: {exc}")from exc
 except BaseException:z.__exit__(*sys.exc_info());raise
 try:
  if not os.path.samestat(os.fstat(ext_dir_fd),os.lstat(ext_hooks_dir)):raise RuntimeError(f"concurrent replacement detected on Git hooks dispatcher directory: {ext_hooks_dir}")
  pre_ext_entries={}
  try:
   for b7 in sorted(os.listdir(ext_dir_fd)):
    bj,be=_read_entry_at_dirfd(ext_dir_fd,b7)
    if bj!="absent":pre_ext_entries[b7]=(bj,be)
  except OSError as exc:
   if created_ext_dir and os.path.samestat(os.fstat(ext_dir_fd),os.lstat(ext_hooks_dir)):
    try:ext_hooks_dir.rmdir()
    except OSError:pass
   raise RuntimeError(f"cannot snapshot existing dispatcher directory {ext_hooks_dir}: {exc}")from exc
  mutated_ext_names=set()
  displaced_ext_backup=[""]
  def _rollback_ext_dir_mutations()->List[str]:
   d=[]
   pending=set(mutated_ext_names)
   b=("pre-push" not in pending)
   c=displaced_ext_backup[0]
   if c and c in pending and c not in pre_ext_entries:
    try:
     if _read_entry_at_dirfd(ext_dir_fd,"pre-push")==pre_ext_entries.get("pre-push"):b=True;pending.discard("pre-push")
     else:
      i,_=_read_entry_at_dirfd(ext_dir_fd,c)
      if i!="absent":
       os.replace(c,"pre-push",src_dir_fd=ext_dir_fd,dst_dir_fd=ext_dir_fd)
       if _read_entry_at_dirfd(ext_dir_fd,"pre-push")==pre_ext_entries.get("pre-push"):
        b=True
        pending.discard("pre-push")
        if _read_entry_at_dirfd(ext_dir_fd,c)[0]=="absent":pending.discard(c)
    except OSError:pass
   for nm in sorted(n for n in pending if ".wb-chained" not in n):
    a=pre_ext_entries.get(nm)
    e=a if a is not None else("absent",None)
    try:
     f,_=_read_entry_at_dirfd(ext_dir_fd,nm)
     if a is None:
      if f in("file","symlink"):os.unlink(nm,dir_fd=ext_dir_fd)
     elif a[0]=="symlink":
      if f in("file","symlink"):os.unlink(nm,dir_fd=ext_dir_fd)
      os.symlink(a[1],nm,dir_fd=ext_dir_fd)
     elif a[0]=="file":_atomic_write_at_dirfd(ext_dir_fd,nm,a[1][0],a[1][1])
     g=_read_entry_at_dirfd(ext_dir_fd,nm)
     if g!=e:raise OSError(f"restored state verification mismatch for {nm!r}")
     if nm=="pre-push":b=True
    except OSError as r_exc:h=f" (recovery backup retained at {ext_hooks_dir/c})" if(nm=="pre-push" and c)else "";d.append(f"failed restoring {ext_hooks_dir/nm}: {r_exc}{h}")
   for nm in sorted(n for n in pending if ".wb-chained" in n):
    a=pre_ext_entries.get(nm)
    if a is None and nm==c and not b:continue
    try:
     f,_=_read_entry_at_dirfd(ext_dir_fd,nm)
     if a is None:
      if f in("file","symlink"):os.unlink(nm,dir_fd=ext_dir_fd)
     elif a[0]=="symlink":
      if f in("file","symlink"):os.unlink(nm,dir_fd=ext_dir_fd)
      os.symlink(a[1],nm,dir_fd=ext_dir_fd)
     elif a[0]=="file":_atomic_write_at_dirfd(ext_dir_fd,nm,a[1][0],a[1][1])
    except OSError as b_exc:d.append(f"failed restoring backup slot {ext_hooks_dir/nm}: {b_exc}")
   try:os.fsync(ext_dir_fd)
   except OSError:pass
   if not d:
    try:
     if(created_ext_dir and os.path.lexists(ext_hooks_dir)and os.path.samestat(os.fstat(ext_dir_fd),os.lstat(ext_hooks_dir))):ext_hooks_dir.rmdir()
    except OSError:pass
   return d
  ap={"hook":str(ext_hooks_dir/"pre-push"),"chained":y,"preserved":False}
  try:
   a=""
   f=pre_ext_entries.get("pre-push")
   if f is not None and f[0]=="file" and _is_modified_managed_hook_bytes(f[1][0]):raise RuntimeError(f"modified workbench hook wrapper conflict at {ext_hooks_dir/'pre-push'}; preserving customized hook untouched")
   ext_baks=[]
   for bk in pre_ext_entries:
    if bk=="pre-push.wb-chained":ext_baks.append((1,bk))
    elif bk.startswith("pre-push.wb-chained."):
     bl=bk[len("pre-push.wb-chained."):]
     if bl.isdigit()and int(bl)>=2:ext_baks.append((int(bl),bk))
   ext_baks.sort(key=lambda pair:pair[0])
   ab=bool(f is not None and f[0]=="file" and len(f[1][0])<=4096 and _is_valid_managed_hook_text(f[1][0].decode("utf-8",errors="replace")))
   o=""
   g=None
   h=None
   l=""
   if ab and f is not None:
    bf=f[1][0].decode("utf-8",errors="replace")
    for ay in bf.splitlines():
     if ay.startswith("# wb-chained-backup:"):
      az=ay.split(":",1)[1].strip()
      if az and az!="none":
       if az not in pre_ext_entries:raise RuntimeError(f"recorded chained pre-push backup is missing ({ext_hooks_dir/az}); refusing reinstall")
       a=az
     elif ay.startswith("# wb-chained-exec:"):
      b8=ay.split(":",1)[1].strip()
      if b8 in("0","1"):g=(b8=="1")
     elif ay.startswith("# wb-chained-kind:"):
      b9=ay.split(":",1)[1].strip()
      if b9 in("file","symlink"):h=b9
     elif ay.startswith("# wb-chained-target-hex:"):
      ba=ay.split(":",1)[1].strip()
      if ba:l=bytes.fromhex(ba).decode("utf-8",errors="surrogateescape")
    if a:
     a1=pre_ext_entries.get(a)
     if a1 is not None:
      if g is None and a1[0]=="file":g=bool((a1[1][1]&0o111)!=0)
      if h is None and a1[0]in("file","symlink"):
       h=a1[0]
       if a1[0]=="symlink":l=str(a1[1]or "")
   elif f is not None:
    if not ext_baks and "pre-push.wb-chained" not in pre_ext_entries:o="pre-push.wb-chained"
    else:
     an=max({1}|{idx for idx,_n in ext_baks})+1
     while f"pre-push.wb-chained.{an}" in pre_ext_entries:an+=1
     o=f"pre-push.wb-chained.{an}"
    a=o
    if f[0]=="file":g=bool((f[1][1]&0o111)!=0);h="file"
    elif f[0]=="symlink":g=bool(os.access(ext_hooks_dir/"pre-push",os.X_OK));h="symlink";l=str(f[1]or "")
    else:g=bool(os.access(ext_hooks_dir/"pre-push",os.X_OK))
   bb=_wrapper_script(pre_push_bin,a,external_hooks_dir=ext_src_spec,chained_exec=g if a else None,chained_kind=h if a else None,chained_target=l if(a and h=="symlink")else "",)
   if not _is_valid_managed_hook_text(bb):raise RuntimeError("generated pre-push wrapper failed template validation")
   ad=bb.encode("utf-8")
   if o:
    au=f".pre-push.{os.getpid()}.{time.monotonic_ns()}.tmp"
    b0=os.open(au,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,"O_NOFOLLOW",0),0o600,dir_fd=ext_dir_fd)
    bc=False
    try:
     try:os.fchmod(b0,0o600);wbconf.write_all_bytes(b0,ad);os.fsync(b0);os.fchmod(b0,0o755)
     finally:os.close(b0)
     if os.environ.get("WB_SIMULATE_HOOK_WRITE_FAIL")=="1":raise OSError("Simulated pre-push wrapper staging failure")
     _create_backup_noreplace("pre-push",o,dir_fd=ext_dir_fd)
     displaced_ext_backup[0]=o
     mutated_ext_names.add(o)
     mutated_ext_names.add("pre-push")
     os.replace(au,"pre-push",src_dir_fd=ext_dir_fd,dst_dir_fd=ext_dir_fd)
     bc=True
    finally:
     if not bc:
      try:os.unlink(au,dir_fd=ext_dir_fd)
      except OSError:pass
   else:_atomic_write_at_dirfd(ext_dir_fd,"pre-push",ad,0o755,check_sim_fail=True);mutated_ext_names.add("pre-push")
   for ac in sorted(PASSTHROUGH_CLIENT_HOOKS):
    a4=pre_ext_entries.get(ac)
    if a4 is not None and a4[0]=="file" and _is_modified_managed_hook_bytes(a4[1][0]):raise RuntimeError(f"modified workbench passthrough hook conflict at {ext_hooks_dir/ac}; preserving customized hook untouched")
    aj=bool(a4 is not None and a4[0]=="file" and len(a4[1][0])<=4096 and _is_valid_managed_hook_text(a4[1][0].decode("utf-8",errors="replace")))
    if a4 is None or aj:
     bd=_external_dir_passthrough_script(ext_src_spec,ac)
     if not _is_valid_managed_hook_text(bd):raise RuntimeError(f"generated passthrough script for {ac} failed template validation")
     bg=bd.encode("utf-8")
     _atomic_write_at_dirfd(ext_dir_fd,ac,bg,0o755)
     mutated_ext_names.add(ac)
   if not os.path.samestat(os.fstat(ext_dir_fd),os.lstat(ext_hooks_dir)):raise RuntimeError(f"concurrent replacement detected on Git hooks dispatcher directory: {ext_hooks_dir}")
   os.fsync(ext_dir_fd)
  except BaseException as stage_exc:
   b1=_rollback_ext_dir_mutations()
   if b1:
    if isinstance(stage_exc,(KeyboardInterrupt,SystemExit)):raise
    raise RuntimeError(f"hook dispatcher install failed ({stage_exc}); rollback incomplete: {'; '.join(b1)}")from stage_exc
   raise
  r=(["git","--git-dir",j]if(e=="--worktree" and j)else["git","-C",rp])
  ae=a if a else "none"
  aq={"previous_local_hooks_path":t,"config_scope":e,"installed_hooks_path":str(ext_hooks_dir),"external_source_hooks_dir":ext_src_spec,"chained_backup":ae,}
  if j:aq["worktree_git_dir"]=j
  af=(json.dumps(aq,indent=2,sort_keys=True)+"\n").encode("utf-8")
  try:
   rc=subprocess.run(r+["config",e,"core.hooksPath",str(ext_hooks_dir)],capture_output=True,text=True,env=m,timeout=5,)
   if rc.returncode!=0:raise RuntimeError(f"git config {e} core.hooksPath failed: {(rc.stderr or rc.stdout).strip()}")
   av=resolve_effective_hooks_dir(rp)
   if av is None or os.path.realpath(av)!=os.path.realpath(ext_hooks_dir):raise RuntimeError(f"effective core.hooksPath for {rp} resolves to {av} instead of {ext_hooks_dir}")
   _atomic_write_at_dirfd(ext_dir_fd,a8.name,af,0o600)
   mutated_ext_names.add(a8.name)
   os.fsync(ext_dir_fd)
   if not os.path.samestat(os.fstat(ext_dir_fd),os.lstat(ext_hooks_dir)):raise RuntimeError(f"concurrent replacement detected on Git hooks dispatcher directory: {ext_hooks_dir}")
   record_repo_hook_install(rp,ext_hooks_dir,chained_backup=ae,worktree_git_dir=j)
  except BaseException as exc:
   a6=s or ""
   try:b2=_git_config_get_strict(r+["config",e,"--get","core.hooksPath"],m)
   except RuntimeError:b2="<unknown>"
   if b2==a6:a2=True
   else:
    a2=False
    try:
     if isinstance(s,str)and s:bm=subprocess.run(r+["config",e,"core.hooksPath",s],capture_output=True,text=True,env=m,timeout=5);ag=bm.returncode==0
     else:bm=subprocess.run(r+["config",e,"--unset","core.hooksPath"],capture_output=True,text=True,env=m,timeout=5);ag=bm.returncode in(0,5)
     if ag:b4=_git_config_get_strict(r+["config",e,"--get","core.hooksPath"],m);a2=(b4==a6)
    except(OSError,subprocess.SubprocessError,RuntimeError):a2=False
   if a2:
    ar=_rollback_ext_dir_mutations()
    if ar:
     if isinstance(exc,(KeyboardInterrupt,SystemExit)):raise
     raise RuntimeError(f"failed configuring external worktree hooks dispatcher ({exc}); rollback incomplete: {'; '.join(ar)}")from exc
   else:
    try:_atomic_write_at_dirfd(ext_dir_fd,a8.name,af,0o600);os.fsync(ext_dir_fd)
    except OSError:pass
    if isinstance(exc,(KeyboardInterrupt,SystemExit)):raise
    raise RuntimeError(f"failed configuring external worktree hooks dispatcher ({exc}); " f"ALSO failed restoring {e} core.hooksPath (preserved active dispatcher and recovery metadata in {ext_hooks_dir})")from exc
   if isinstance(exc,(KeyboardInterrupt,SystemExit)):raise
   raise RuntimeError(f"failed configuring external worktree hooks dispatcher: {exc}")from exc
 finally:
  try:os.close(ext_dir_fd)
  except OSError:pass
  z.__exit__(None,None,None)
 ap["chained"]=y
 return ap
def preserve_local_hooks_for_repo(repo:str|Path,pre_push_bin:str,dry:bool=False)->Dict[str,Any]:
 a=contextlib.nullcontext()if dry else _hold_repo_hooks_lock()
 with a:return _preserve_local_hooks_for_repo_locked(repo,pre_push_bin,dry=dry)
def _preserve_local_hooks_for_repo_locked(repo,pre_push_bin,dry=False):
 rp=str(repo)
 l=wbconf.git_common_dir(rp)
 if not l:raise RuntimeError(f'not a Git repository: {repo}')
 c=os.path.realpath(l)
 o=Path(c)/'hooks'
 d=o/'.wb-preserved-hookspath.json'
 e=wbconf.scrub_git_context_env(_no_replace_env())
 f=_git_config_get_strict(['git','--git-dir',c,'config','--local','--get','core.hooksPath'],e)or None
 b=None
 a=f
 if d.is_file()and(not d.is_symlink()):
  b=d.read_bytes()
  j=json.loads(b.decode('utf-8'))
  if isinstance(j,dict)and 'previous_local_hooks_path' in j:a=j['previous_local_hooks_path']
 n=_is_our_managed_hook(o/'pre-push')
 g=install_pre_push_hook_at(o,pre_push_bin,dry=dry)
 if not dry:
  h=Path(g['chained']).name if g.get('chained')else 'none'
  try:
   rc=subprocess.run(['git','--git-dir',c,'config','--local','core.hooksPath',str(o)],capture_output=True,text=True,env=e,timeout=5)
   if rc.returncode!=0:raise RuntimeError(f'git config --local core.hooksPath failed: {(rc.stderr or rc.stdout).strip()}')
   p=resolve_effective_hooks_dir(rp)
   if p is None or os.path.realpath(p)!=os.path.realpath(o):raise RuntimeError(f'effective core.hooksPath for {rp} resolves to {p} instead of {o} (overridden by higher-precedence --worktree or environment Git config)')
   wbconf.atomic_write_json(d,{'previous_local_hooks_path':a,'installed_hooks_path':str(o),'chained_backup':h},fsync_parent=True)
   record_repo_hook_install(c,o,chained_backup=h)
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
    if not n:uninstall_pre_push_hook_at(o,recorded_chained=h)
   else:
    try:wbconf.atomic_write_json(d,{'previous_local_hooks_path':a,'installed_hooks_path':str(o),'chained_backup':h},fsync_parent=True)
    except OSError:pass
   if isinstance(exc,(KeyboardInterrupt,SystemExit)):raise
   raise RuntimeError(f'failed persisting preserved local hooks metadata: {exc}')from exc
 g['local_hooks_dir']=str(o)
 return g
def uninstall_repo_pre_push_hook(repo:str|Path,hooks_dir:Path,dry:bool=False,_registry_locked:bool=False,recorded_chained:Optional[str]=None,worktree_git_dir:str='',fallback_prev_hooks_path:Any=_UNSET,fallback_config_scope:str='--local')->bool:
 a=contextlib.nullcontext()if dry or _registry_locked else _hold_repo_hooks_lock()
 with a:return _uninstall_repo_pre_push_hook_locked(repo,hooks_dir,dry=dry,_registry_locked=True,recorded_chained=recorded_chained,worktree_git_dir=worktree_git_dir,fallback_prev_hooks_path=fallback_prev_hooks_path,fallback_config_scope=fallback_config_scope)
def _uninstall_repo_pre_push_hook_locked(repo,hooks_dir,dry=False,_registry_locked=True,recorded_chained=None,worktree_git_dir='',fallback_prev_hooks_path=_UNSET,fallback_config_scope='--local'):
 k=hooks_dir/'.wb-preserved-hookspath.json'
 l=recorded_chained
 d=worktree_git_dir
 if not d:
  o=wbconf.scrub_git_context_env(_no_replace_env())
  try:
   B=subprocess.run(['git','-C',str(repo),'config','--includes','--show-scope','--get-all','core.hooksPath'],capture_output=True,text=True,env=o,timeout=5)
   if B.returncode==0 and B.stdout.strip():
    p=[ln for ln in B.stdout.splitlines()if ln.strip()]
    if p and p[-1].split('\t',1)[0].strip().lower()=='worktree':d=_resolve_repo_worktree_gitdir(str(repo),o)
  except(OSError,subprocess.SubprocessError):pass
 c=_load_verified_admin_preserved_meta(repo,hooks_dir,wt_git_dir=d,_registry_locked=_registry_locked,require_owned=True)
 q=False
 h=False
 if c is None and fallback_prev_hooks_path is not _UNSET:c={'installed_hooks_path':str(hooks_dir),'previous_local_hooks_path':fallback_prev_hooks_path,'config_scope':fallback_config_scope}
 if c is not None:
  if isinstance(c.get('chained_backup'),str):l=c['chained_backup']
  if isinstance(c.get('worktree_git_dir'),str)and c['worktree_git_dir']:d=c['worktree_git_dir']
  q=bool(c.get('external_source_hooks_dir'))
 r,f=_canonical_repo_and_git_dir(repo)
 w=_is_hooks_dir_registered_for_repo(f,r,hooks_dir,wt_git_dir=d,_locked=_registry_locked)
 s=bool(f and _is_git_admin_managed_hooks_dir(f,hooks_dir,wt_git_dir=d))
 if c is None and(not w)and(not s):return False
 e=False
 if not s:
  m=_repo_hooks_registry_path()
  if m.is_file()and(not m.is_symlink()):
   x=os.path.realpath(hooks_dir)
   y=os.path.realpath(d)if d else ''
   z=y or f or r or os.path.realpath(str(repo))
   for i in _load_repo_hooks_registry_strict(m):
    if i.get('hooks_dir')!=x:continue
    t=i.get('worktree_git_dir')or i.get('git_dir')or i.get('repo')or ''
    if t and t!=z:e=True;break
 _q=contextlib.nullcontext()if dry or e else _hold_hooks_dir_lock(hooks_dir)
 with _q:
  if not e:uninstall_pre_push_hook_at(hooks_dir,dry=True,recorded_chained=l)
  a=[]
  A='--local'
  b={}
  g=''
  if c is not None:
   if dry:h=True
   else:
    b=wbconf.scrub_git_context_env(_no_replace_env())
    A=str(c.get('config_scope')or '--local')
    if A not in('--local','--worktree'):A='--local'
    if A=='--worktree':a=['git','--git-dir',d]if d and os.path.isdir(d)else['git','-C',str(repo)]
    else:a=['git','--git-dir',f]if f else['git','-C',str(repo)]
    u=str(c.get('installed_hooks_path')or '')
    j=c.get('previous_local_hooks_path')
    g=_git_config_get_strict(a+['config',A,'--get','core.hooksPath'],b)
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
 c=str(repo)
 d=wbconf.git_common_dir(c)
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
 rp=str(repo)
 d=wbconf.git_common_dir(rp)
 if not d:return None
 e=resolve_worktree_toplevel(rp)
 g=Path(e)if e else Path(d)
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
  d=c.replace('\r\n','\n')
  a=d.split('\n')
  return len(a)>=4 and a[0]=='#!/bin/sh' and(a[1]==HOOK_MARKER)and _is_valid_managed_hook_text(c)
 except OSError:return False
def _is_active_managed_pre_push(path):
 if not _is_our_managed_pre_push_wrapper(path)or not os.access(path,os.X_OK):return False
 try:
  with open(path,encoding='utf-8',errors='replace')as f:d=f.read(4096).replace('\r\n','\n')
  a=d.split('\n')
  c=shlex.split(a[-2])
  b=c[1]if len(c)>=2 else ''
  return bool(b and os.path.isfile(b)and os.access(b,os.X_OK))
 except(OSError,ValueError):return False
def _wrapper_script(pre_push_bin,chained_name='',external_hooks_dir='',chained_exec=None,chained_kind=None,chained_target=''):
 _reject_control_chars_in_hook_spec(pre_push_bin,'pre-push binary path')
 _reject_control_chars_in_hook_spec(chained_name,'chained backup name')
 _reject_control_chars_in_hook_spec(external_hooks_dir,'external hooks directory')
 d=chained_name if chained_name else 'none'
 a=['#!/bin/sh',HOOK_MARKER,f'# wb-chained-backup: {d}']
 if d!='none' and chained_exec is not None:a.append(f"# wb-chained-exec: {('1' if chained_exec else '0')}")
 if d!='none' and chained_kind in('file','symlink'):
  a.append(f'# wb-chained-kind: {chained_kind}')
  if chained_kind=='symlink' and chained_target:c=chained_target.encode('utf-8',errors='surrogateescape').hex();a.append(f'# wb-chained-target-hex: {c}')
 if external_hooks_dir:a.append(f'# wb-chained-external-dir: {external_hooks_dir}')
 a.append(f'exec {shlex.quote(pre_push_bin)} run --invoked-hook "$0" -- "$@"')
 a.append('')
 b=NL.join(a)
 if len(b.encode('utf-8',errors='surrogateescape'))>4096:raise ValueError('generated pre-push wrapper exceeds 4096-byte budget')
 return b
def _parse_managed_pre_push_wrapper_meta(path):
 if not _is_our_managed_hook(path):return None
 try:e=path.read_bytes()
 except OSError:return None
 if len(e)>4096:return None
 f=e.decode('utf-8',errors='replace')
 b={'has_backup':False,'backup_path':None,'chained_exec':None,'chained_kind':None,'chained_target':'','external_dir':None}
 for c in f.splitlines():
  if c.startswith('# wb-chained-backup:'):
   b['has_backup']=True
   a=c.split(':',1)[1].strip()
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
 m=_parse_managed_pre_push_wrapper_meta(path)
 return(m['chained_kind'],m['chained_target'])if m is not None else(None,'')
def _read_recorded_chained_exec(path):
 m=_parse_managed_pre_push_wrapper_meta(path)
 return m['chained_exec']if m is not None else None
def _read_recorded_external_hooks_dir(path):
 m=_parse_managed_pre_push_wrapper_meta(path)
 return m['external_dir']if m is not None else None
def _read_recorded_chained_backup(path):
 m=_parse_managed_pre_push_wrapper_meta(path)
 return(bool(m['has_backup']),m['backup_path'])if m is not None else(False,None)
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
 e.sort(key=lambda pair:pair[0])
 return[p for f,p in e]
def _next_chained_backup_slot(hooks_dir,existing_backups=None):
 b=existing_backups if existing_backups is not None else _list_chained_backups(hooks_dir)
 c=hooks_dir/'pre-push.wb-chained'
 if not b and(not os.path.lexists(c)):return c
 d={1}
 for p in b:
  if p.name.startswith('pre-push.wb-chained.'):
   a=p.name[len('pre-push.wb-chained.'):]
   if a.isdigit():d.add(int(a))
 e=max(d)+1
 while os.path.lexists(hooks_dir/f'pre-push.wb-chained.{e}'):e+=1
 return hooks_dir/f'pre-push.wb-chained.{e}'
def install_pre_push_hook_at(hooks_dir:Path,pre_push_bin:str,dry:bool=False,on_mutated:Optional[Callable[[Path],None]]=None,on_before_mutate:Optional[Callable[[Path,Optional[Path]],None]]=None,external_hooks_dir:str='')->Dict[str,Any]:
 r=contextlib.nullcontext()if dry else _hold_hooks_dir_lock(hooks_dir)
 with r:
  x=hooks_dir/'pre-push'
  if _is_modified_managed_hook(x):raise RuntimeError(f'modified workbench hook wrapper conflict at {x}; preserving customized hook untouched')
  e=None
  g=''
  b=None
  a=None
  c=''
  if _is_our_managed_pre_push_wrapper(x):
   s,y=_read_recorded_chained_backup(x)
   b=_read_recorded_chained_exec(x)
   a,c=_read_recorded_chained_kind_and_target(x)
   if s:
    if y is not None and(not os.path.lexists(y)):raise RuntimeError(f'recorded chained pre-push backup is missing ({y}); refusing reinstall so missing backup reference is preserved')
    g=y.name if y is not None else ''
    if y is not None:
     if b is None:b=bool(y.is_file()and os.access(y,os.X_OK))
     if a is None:
      if y.is_symlink():a='symlink';c=os.readlink(y)
      elif y.is_file():a='file'
   else:
    k=_list_chained_backups(hooks_dir)
    g=k[-1].name if k else ''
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
   n=_list_chained_backups(hooks_dir)
   h=n[-1]if n else None
   m=False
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
  hooks_dir.mkdir(parents=True,exist_ok=True)
  q=os.open(str(hooks_dir),os.O_RDONLY|getattr(os,'O_DIRECTORY',0)|getattr(os,'O_NOFOLLOW',0))
  try:
   if not os.path.samestat(os.fstat(q),os.lstat(hooks_dir)):raise RuntimeError(f'concurrent replacement on Git hooks directory: {hooks_dir}')
  finally:os.close(q)
  j,v=tempfile.mkstemp(prefix='.pre-push.',suffix='.tmp',dir=str(hooks_dir))
  i=Path(v)
  w=o.encode('utf-8')
  try:
   try:os.fchmod(j,384);wbconf.write_all_bytes(j,w);os.fsync(j);os.fchmod(j,493)
   finally:os.close(j)
   if os.environ.get('WB_SIMULATE_HOOK_WRITE_FAIL')=='1':raise OSError('Simulated pre-push wrapper staging failure')
   d=None
   if e is not None and os.path.lexists(x):
    if on_before_mutate is not None:on_before_mutate(e,x)
    _create_backup_noreplace('pre-push',e.name,hooks_dir=hooks_dir)
    d=e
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
 f,c=_read_recorded_chained_kind_and_target(wrapper_p)if wrapper_p is not None and wrapper_p.is_file()else(None,'')
 d=_read_recorded_chained_exec(wrapper_p)if wrapper_p is not None and wrapper_p.is_file()else None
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
  d=_list_chained_backups(hooks_dir)
  h=_is_our_managed_pre_push_wrapper(i)
  a=None
  f=False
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
   wbconf.fsync_dir(hooks_dir)
   return True
  if a is not None and(not os.path.lexists(i)):
   j=_validate_recorded_chained_backup_err(None,a)
   if j:raise RuntimeError(f'{j}; retaining registry entry for recovery')
   if dry:return True
   if on_before_mutate is not None:on_before_mutate(i,a);on_before_mutate(a,None)
   os.replace(a,i)
   wbconf.fsync_dir(hooks_dir)
   if on_mutated is not None:on_mutated(a);on_mutated(i)
   return True
  return False
def _git_env_for_home(home_dir):
 a=dict(os.environ)
 a['HOME']=str(home_dir)
 if 'XDG_CONFIG_HOME' not in a:a['XDG_CONFIG_HOME']=str(home_dir/'.config')
 return a
def resolve_global_configured_hooks_dir(home_dir:Path)->Tuple[str,Optional[Path]]:
 e=_git_env_for_home(home_dir)
 g=Path(os.path.expanduser(e.get("XDG_CONFIG_HOME")or str(home_dir/".config")))
 h=[g/"git"/"config",home_dir/".gitconfig"]
 a=""
 for cf in h:
  if not cf.exists()and not cf.is_symlink():continue
  try:r=subprocess.run(["git","config","-z","--file",str(cf),"--includes","--get-all","core.hooksPath"],capture_output=True,text=False,env=e,timeout=5,)
  except(OSError,subprocess.SubprocessError)as exc:raise RuntimeError(f"git config --file {cf} core.hooksPath failed: {exc}")from exc
  if r.returncode==1 and not(r.stderr or b"").strip():continue
  if r.returncode!=0:i=((r.stderr or b"")or(r.stdout or b"")).decode("utf-8",errors="replace").strip();raise RuntimeError(f"git config --file {cf} core.hooksPath failed (exit {r.returncode}): {i}")
  d=[b.decode("utf-8",errors="surrogateescape")for b in(r.stdout or b"").split(b"\x00")if b]
  for v_item in d:
   if any(c in v_item for c in("\r","\n","\x00")):raise RuntimeError(f"refused global core.hooksPath containing CR/LF/NUL control characters in {cf}")
  if d:a=d[-1]
 if not a:return "",None
 f=os.path.expanduser(a)
 return a,(Path(f)if os.path.isabs(f)else None)
def inspect_global_pre_push_hook(home_dir:Optional[Path]=None,timeout:float=0.25)->str:
 if str(wbconf.load().get('git_hooks_mode')or 'global').strip().lower()=='repo':return ''
 h=home_dir if home_dir is not None else Path(os.path.expanduser('~'))
 i=Path(os.path.expanduser(os.environ.get('XDG_CONFIG_HOME')or str(h/'.config')))
 b=i/'git'/'config'
 c=h/'.gitconfig'
 m=None
 d=False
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
    r=subprocess.run(['git','config','--file',str(a),'--includes','--get-all','core.hooksPath'],capture_output=True,text=True,env=k,timeout=timeout)
    f=[ln.strip()for ln in(r.stdout or '').splitlines()if ln.strip()]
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
 e=_global_wrapped_registry_path(share_dir)
 if e.is_symlink():raise RuntimeError(f'refused symlinked global wrapped hooks registry: {e}')
 if not e.exists():return[]
 try:
  d=json.loads(e.read_text(encoding='utf-8'))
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
 except(OSError,ValueError)as exc:raise RuntimeError(f'corrupted global wrapped hooks registry {e}: {exc}')from exc
def load_tracked_global_wrapped_dirs(share_dir:Path)->List[str]:return[e["hooks_dir"]for e in _load_tracked_global_wrapped_entries(share_dir)]
def _record_global_wrapped_dir(share_dir,hooks_dir,chained_backup='none',on_mutated=None,on_before_mutate=None):
 k=_global_wrapped_registry_path(share_dir)
 j=_load_tracked_global_wrapped_entries(share_dir)
 f=os.path.realpath(str(hooks_dir))
 c=chained_backup if chained_backup else 'none'
 g=False
 d=False
 for e in j:
  if e['hooks_dir']==f:
   g=True
   if e.get('chained_backup')!=c:e['chained_backup']=c;d=True
   break
 if not g:j.append({'hooks_dir':f,'chained_backup':c});d=True
 if d:
  share_dir.mkdir(parents=True,exist_ok=True)
  a,h=tempfile.mkstemp(prefix=f'.{k.name}.',suffix='.tmp',dir=str(share_dir))
  b=Path(h)
  i=(json.dumps(j,indent=2,sort_keys=True)+'\n').encode('utf-8')
  try:
   try:os.fchmod(a,384);wbconf.write_all_bytes(a,i);os.fsync(a)
   finally:os.close(a)
   if on_before_mutate is not None:on_before_mutate(k,b)
   os.replace(b,k)
   wbconf.fsync_dir(share_dir)
  finally:
   if os.path.lexists(b):b.unlink(missing_ok=True)
  if on_mutated is not None:on_mutated(k)
 return[e['hooks_dir']for e in j]
def install_global_git_hooks(home_dir:Path,share_dir:Path,pre_push_bin:str,dry:bool=False,on_mutated:Optional[Callable[[Path],None]]=None,on_before_mutate:Optional[Callable[[Path,Optional[Path]],None]]=None,on_before_gitconfig_hookspath:Optional[Callable[[Path,Path],None]]=None)->Dict[str,Any]:
 e=home_dir/'.gitconfig'
 w=managed_git_hooks_dir(share_dir)
 i=_git_env_for_home(home_dir)
 m=Path(os.path.expanduser(i.get('XDG_CONFIG_HOME')or str(home_dir/'.config')))
 n=m/'git'/'config'
 if share_dir.is_symlink()or w.is_symlink()or(os.path.lexists(w)and(not w.is_dir())):raise RuntimeError(f'refused symlinked or non-directory managed Git hooks directory: {w}')
 r,f=resolve_global_configured_hooks_dir(home_dir)
 if r:
  if f is None:raise RuntimeError(f'global core.hooksPath is relative ({r!r}); set an absolute core.hooksPath or unset it so workbench pre-push enforcement applies deterministically across repositories')
  if os.path.realpath(f)!=os.path.realpath(w):h=install_pre_push_hook_at(f,pre_push_bin,dry=dry,on_mutated=on_mutated,on_before_mutate=on_before_mutate);j=Path(h['chained']).name if h.get('chained')else 'none';o=load_tracked_global_wrapped_dirs(share_dir)if dry else _record_global_wrapped_dir(share_dir,f,chained_backup=j,on_mutated=on_mutated,on_before_mutate=on_before_mutate);return{'mode':'wrapped-existing','hooks_dir':str(f),'wrapped_dirs':o,'chained_backup':j,'gitconfig':str(e),'detail':h}
 for t in(e,n):
  if t.is_symlink():raise RuntimeError(f'refused writing through symlinked Git config {t} (-> {os.path.realpath(t)}); configure core.hooksPath explicitly in your dotfiles or replace the symlink with a regular file')
 if not dry:
  w.mkdir(parents=True,exist_ok=True)
  install_pre_push_hook_at(w,pre_push_bin,dry=False,on_mutated=on_mutated,on_before_mutate=on_before_mutate)
  a=[]
  try:
   for v in PASSTHROUGH_CLIENT_HOOKS:
    c=w/v
    k=_passthrough_script(v).encode('utf-8')
    if c.is_file()and(not c.is_symlink())and os.access(c,os.X_OK):
     try:
      if c.read_bytes()==k:continue
     except OSError:pass
    if not os.path.lexists(c)or _is_our_managed_hook(c):
     b,p=tempfile.mkstemp(prefix=f'.{v}.',suffix='.tmp',dir=str(w))
     d=Path(p)
     try:os.fchmod(b,384);wbconf.write_all_bytes(b,k);os.fsync(b);os.fchmod(b,493)
     except BaseException:os.close(b);d.unlink(missing_ok=True);raise
     os.close(b)
     a.append((d,c))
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
 o=home_dir/'.gitconfig'
 gdir=managed_git_hooks_dir(share_dir)
 j=_git_env_for_home(home_dir)
 s=(state_entry or{}).get('mode')
 g=(state_entry or{}).get('hooks_dir')
 wrapped_entries=_load_tracked_global_wrapped_entries(share_dir)
 d={e['hooks_dir']:e.get('chained_backup')for e in wrapped_entries}
 a=[e['hooks_dir']for e in wrapped_entries]
 for i in(state_entry or{}).get('wrapped_dirs')or[]:
  if isinstance(i,str)and i and(i not in a):a.append(i)
 if s=='wrapped-existing' and isinstance(g,str)and g:
  if g not in a:a.append(g)
  if g not in d and isinstance((state_entry or{}).get('chained_backup'),str):d[g]=str((state_entry or{})['chained_backup'])
 b=[]
 c=[]
 for k in a:
  z=Path(k)
  l=d.get(k)
  f={'hooks_dir':k}
  if l:f['chained_backup']=l
  if not z.is_dir():c.append(f'wrapped global hooks directory unavailable: {z}');b.append(f);continue
  try:uninstall_pre_push_hook_at(z,recorded_chained=l,on_mutated=on_mutated,on_before_mutate=on_before_mutate)
  except(OSError,RuntimeError)as exc:c.append(f'{z}: {exc}');b.append(f)
 m=_global_wrapped_registry_path(share_dir)
 if b:
  share_dir.mkdir(parents=True,exist_ok=True)
  a3,a4=tempfile.mkstemp(prefix=f'.{m.name}.',suffix='.tmp',dir=str(share_dir))
  a0=Path(a4)
  try:
   try:os.fchmod(a3,384);wbconf.write_all_bytes(a3,(json.dumps(b,indent=2,sort_keys=True)+'\n').encode('utf-8'));os.fsync(a3)
   finally:os.close(a3)
   if on_before_mutate is not None:on_before_mutate(m,a0)
   os.replace(a0,m)
   wbconf.fsync_dir(share_dir)
   if on_mutated is not None:on_mutated(m)
  finally:
   if os.path.lexists(a0):a0.unlink(missing_ok=True)
 elif m.exists():
  if on_before_mutate is not None:on_before_mutate(m,None)
  m.unlink(missing_ok=True)
  if on_mutated is not None:on_mutated(m)
 if c:raise RuntimeError('failed restoring wrapped global hooks: '+'; '.join(c))
 n=False
 if o.exists()or o.is_symlink():
  q=_git_config_get_strict(['git','config','--file',str(o),'--get','core.hooksPath'],j)
  h=os.path.expanduser(q)if q else ''
  if h and os.path.realpath(h)==os.path.realpath(gdir):n=True
 if n:
  if o.is_symlink():raise RuntimeError(f'refused modifying symlinked Git config {o}')
  if os.path.lexists(str(o)+'.lock'):raise RuntimeError(f'Git config lockfile exists: {o}.lock')
  if on_before_mutate is not None:
   w=o.lstat().st_mode&0o777
   a2,a5=tempfile.mkstemp(prefix='.gitconfig.',suffix='.tmp',dir=str(home_dir))
   y=Path(a5)
   try:
    try:os.fchmod(a2,0o600);wbconf.write_all_bytes(a2,o.read_bytes());os.fsync(a2);os.fchmod(a2,w)
    finally:os.close(a2)
    t=subprocess.run(['git','config','--file',str(y),'--unset','core.hooksPath'],capture_output=True,text=True,env=j,timeout=5)
    if t.returncode not in(0,5):raise RuntimeError(f'git config --unset core.hooksPath failed (exit {t.returncode}): {(t.stderr or t.stdout).strip()}')
    os.chmod(y,w)
    on_before_mutate(o,y)
   finally:
    if os.path.lexists(y):y.unlink(missing_ok=True)
  try:a1=subprocess.run(['git','config','--file',str(o),'--unset','core.hooksPath'],capture_output=True,text=True,env=j,timeout=5)
  except(OSError,subprocess.SubprocessError)as exc:raise RuntimeError(f'git config --unset core.hooksPath failed: {exc}')from exc
  if a1.returncode not in(0,5):raise RuntimeError(f'git config --unset core.hooksPath failed (exit {a1.returncode}): {(a1.stderr or a1.stdout).strip()}')
  r=_git_config_get_strict(['git','config','--file',str(o),'--get','core.hooksPath'],j)
  if r:
   p=os.path.expanduser(r)
   if os.path.realpath(p)==os.path.realpath(gdir):raise RuntimeError('global core.hooksPath still points to managed git-hooks dir after --unset')
  if on_mutated is not None:on_mutated(o)
 if gdir.is_dir():
  uninstall_pre_push_hook_at(gdir,on_mutated=on_mutated,on_before_mutate=on_before_mutate)
  for v in list(gdir.iterdir()):
   if _is_our_managed_hook(v):
    try:
     if on_before_mutate is not None:on_before_mutate(v,None)
     v.unlink()
     if on_mutated is not None:on_mutated(v)
    except OSError:pass
  u=sorted(x.name for x in gdir.iterdir())
  if u:
   print(f"Note: preserved unmanaged file(s) in {gdir}: {', '.join(u)}",file=sys.stderr)
   if on_mutated is not None:on_mutated(gdir)
  else:
   try:
    if on_before_mutate is not None:on_before_mutate(gdir,None)
    gdir.rmdir()
    if on_mutated is not None:on_mutated(gdir)
   except OSError:
    if on_mutated is not None and gdir.exists():on_mutated(gdir)
def uninstall_global_pre_push_cli(hooks_dir:Path,dry:bool=False)->bool:
 h=Path(os.path.expanduser('~'))
 d=Path(os.path.expanduser('~/.local/share/factorio-workbench'))
 t=managed_git_hooks_dir(d)
 e=d/'install-state.json'
 if not e.exists():e=d/'manifest.json'
 a=None
 if e.is_file()and(not e.is_symlink()):
  try:
   f=json.loads(e.read_text(encoding='utf-8'))
   if isinstance(f,dict)and isinstance(f.get('git_hooks'),dict):a=f['git_hooks']
  except(OSError,ValueError):pass
 i=_load_tracked_global_wrapped_entries(d)
 g=h/'.gitconfig'
 p=_git_env_for_home(h)
 j=False
 if g.exists()or g.is_symlink():
  k=_git_config_get_strict(['git','config','--file',str(g),'--get','core.hooksPath'],p)
  b=os.path.expanduser(k)if k else ''
  if b and os.path.realpath(b)==os.path.realpath(t):j=True
 q=bool(t.is_dir()and any((_is_our_managed_hook(c)for c in t.iterdir())))
 l=_is_our_managed_pre_push_wrapper(hooks_dir/'pre-push')
 m=bool(j or q or i or l or a)
 if dry:
  r={n['hooks_dir']for n in i}
  s=list(i)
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
 candidates=[]
 b=os.path.realpath(invoked_hook)if invoked_hook else ""
 a=True
 def _resolve_ext_hook_spec(spec_s:str)->Path:
  a=os.path.expanduser(spec_s)
  if os.path.isabs(a):return Path(a)
  b=resolve_worktree_toplevel(repo)
  return(Path(b)/a)if b else(Path(repo)/a)
 def _validate_recorded_backup(wrapper_p:Path,rec_p:Path)->Optional[str]:
  try:d=rec_p.lstat()
  except OSError:return(f"[wb-pre-push] BLOCKED push: recorded chained pre-push backup is missing ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
  c,a=_read_recorded_chained_kind_and_target(wrapper_p)
  if c=="symlink":
   if not stat.S_ISLNK(d.st_mode):return(f"[wb-pre-push] BLOCKED push: recorded symlink chained pre-push backup changed entry type ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
   try:b=os.readlink(rec_p)
   except OSError:b=""
   if a and b!=a:return(f"[wb-pre-push] BLOCKED push: recorded symlink chained pre-push backup target changed ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
   try:e=rec_p.stat()
   except OSError:return(f"[wb-pre-push] BLOCKED push: recorded symlink chained pre-push backup is dangling ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
   if not stat.S_ISREG(e.st_mode):return(f"[wb-pre-push] BLOCKED push: recorded symlink chained pre-push backup points to non-regular file ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
  else:
   if stat.S_ISLNK(d.st_mode):return(f"[wb-pre-push] BLOCKED push: recorded regular-file chained pre-push backup was replaced by a symlink ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
   if not stat.S_ISREG(d.st_mode):return(f"[wb-pre-push] BLOCKED push: recorded chained pre-push backup is not a regular file ({rec_p}); " f"restore {rec_p} or reinstall your pre-push hook before pushing.")
  if _read_recorded_chained_exec(wrapper_p)is True and not os.access(rec_p,os.X_OK):return(f"[wb-pre-push] BLOCKED push: recorded executable chained pre-push backup lost execute permission ({rec_p}); " f"restore `chmod +x {rec_p}` or reinstall your pre-push hook before pushing.")
  return None
 seen_wraps=set()
 def _collect_hook_or_unwrap(hp:Path,depth:int=0)->Optional[str]:
  if depth>4:return None
  if _is_our_managed_hook(hp):
   c=os.path.realpath(hp)
   if c in seen_wraps:return None
   seen_wraps.add(c)
   a=_read_recorded_external_hooks_dir(hp)
   d,b=_read_recorded_chained_backup(hp)
   if d:
    if b is not None:
     be=_validate_recorded_backup(hp,b)
     if be:return be
     candidates.append(b)
   elif a is None:
    e=_list_chained_backups(hp.parent)
    if e:candidates.append(e[-1])
   if a is not None:return _collect_hook_or_unwrap(_resolve_ext_hook_spec(a)/"pre-push",depth+1)
   return None
  candidates.append(hp)
  return None
 if invoked_hook:
  ih=Path(invoked_hook)
  d=_read_recorded_external_hooks_dir(ih)
  j=_collect_hook_or_unwrap(ih)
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
 k=[]
 h=set()
 for i in candidates:
  if not i.is_file():continue
  f=os.path.realpath(i)
  if f==b or f in h:continue
  if _is_our_managed_hook(i):continue
  if not os.access(i,os.X_OK):continue
  h.add(f)
  k.append(i)
 return k,None
def discover_chained_pre_push_hooks(repo:str,invoked_hook:Optional[str]=None)->List[Path]:a,b=_verify_and_discover_chained_pre_push_hooks(repo,invoked_hook=invoked_hook);return a
def _invoke_chained_hook_preserving_basename(ch,hook_cli_args,stdin_bytes,repo,env):
 if ch.name=='pre-push':return subprocess.run([str(ch)]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=env).returncode
 e=str(ch.parent/'pre-push')
 try:
  with open(ch,'rb')as k:g=k.read(4096)
 except OSError:g=b''
 if g.startswith(b'\x7fELF'):return subprocess.run([e]+list(hook_cli_args),executable=str(ch),input=stdin_bytes,cwd=repo,env=env).returncode
 f=dict(env if env is not None else os.environ)
 f['WB_CHAINED_HOOK_PATH']=str(ch)
 j='__wb_s=$WB_CHAINED_HOOK_PATH; unset WB_CHAINED_HOOK_PATH; . "$__wb_s"'
 if not g.startswith(b'#!'):return subprocess.run(['/bin/sh','-c',j,e]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=f).returncode
 l=g.splitlines()[0][2:].decode('utf-8',errors='surrogateescape').strip()
 h=l.split(None,1)
 i=h[0]if h else ''
 c=h[1].strip()if len(h)>1 else ''
 d=os.path.basename(i)
 a=[i]+([c]if c else[])
 if d=='env' and c:
  b=shlex.split(c)if c=='-S' or c.startswith(('-S ','--split-string'))else c.split()
  while b and b[0]in('-S','--split-string'):b=b[1:]
  if b:d=os.path.basename(b[0]);a=[i,'-S',*b]if len(b)>1 else[i,b[0]]
 if d in('sh','dash','bash','zsh','ksh','ash'):return subprocess.run([*a,'-c',j,e]+list(hook_cli_args),input=stdin_bytes,cwd=repo,env=f).returncode
 if d=='python' or d.startswith('python3'):
  f['WB_CHAINED_HOOK_LOGICAL']=e
  m='def _wb():\n import sys as _s;_s.path[:]=[x for x in _s.path if x!=""];import os;p=os.environ.pop("WB_CHAINED_HOOK_PATH");lp=os.environ.pop("WB_CHAINED_HOOK_LOGICAL",p);_s.argv=_s.argv[1:];rpp=os.environ.get("PYTHONPATH","");epp=bool(rpp)and("" in rpp.split(os.pathsep));pp={f(x)for x in rpp.split(os.pathsep)if x for f in(os.path.abspath,os.path.realpath)}|({"",os.getcwd(),os.path.abspath(os.getcwd()),os.path.realpath(os.getcwd())}if epp else set());cw={"",os.getcwd(),os.path.abspath(os.getcwd()),os.path.realpath(os.getcwd())}-pp;_s.path[:]=[x for x in _s.path if x not in cw];rp=os.path.realpath(p);getattr(_s.flags,"safe_path",0)or _s.path.insert(0,os.path.dirname(rp));import multiprocessing.spawn as _mps;_og=_mps.get_preparation_data\n def _gpd(n):\n  d=_og(n)\n  if d.get("init_main_from_path")==lp:d["init_main_from_path"]=rp\n  return d\n _mps.get_preparation_data=_gpd;_c=compile(open(rp,"rb").read(),lp,"exec");_d=_s.modules["__main__"].__dict__;_b=__builtins__;_ld=_d.get("__loader__");_d.clear();_d.update({"__name__":"__main__","__file__":lp,"__package__":None,"__spec__":None,"__loader__":_ld,"__cached__":None,"__builtins__":_b});return _c,_d\nexec(*_wb())'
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
