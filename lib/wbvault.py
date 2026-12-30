from __future__ import annotations
from contextlib import contextmanager,nullcontext
import datetime
import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any,Callable,Dict,Iterator,List,Optional,Tuple
try:import fcntl
except ImportError:fcntl=None
import wbconf
import wbclean
NL=chr(10)
BLOAT_MAX_BYTES=25*1024
BLOAT_MAX_START_HERE_LINES=45
_OPEN_FENCE_RX=re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_H2_RX=re.compile(r"^## (?!#)(.+)$")
_START_HERE_H2_RX=re.compile(r"^##\s+Next session \(start here\)(?:\s|\(|$)",re.IGNORECASE)
_SUBHEAD_BLOCK_RX=re.compile(r"^### (?!#)(.*)$")
_TOP_BULLET_DATED_RX=re.compile(r"^-\s+(?:\*\*|__|`)*\s*(20\d\d-\d\d-\d\d)\b")
_ISO_DATE_RX=re.compile(r"\b(20\d\d-\d\d-\d\d)\b")
_WIKILINK_ALIAS_RX=re.compile(r"\[\[([^\]|\r\n]+)\|([^\]\r\n]*)\]\]")
def _strip_link_destinations(s:str)->str:
 s=_WIKILINK_ALIAS_RX.sub(lambda m:m.group(2),s)
 out=[]
 i=0
 n=len(s)
 while i<n:
  if s[i]==']' and i+1<n and s[i+1]=='(':
   out.append(']')
   j=i+2
   d=1
   while j<n and d>0:
    if s[j]=='\\' and j+1<n:j+=2;continue
    if s[j]=='(':d+=1
    elif s[j]==')':d-=1
    j+=1
   if d==0:i=j;continue
   i+=1
   continue
  out.append(s[i])
  i+=1
 return ''.join(out)
def _is_valid_iso_date(s):
 try:datetime.date.fromisoformat(s);return True
 except ValueError:return False
def annotate_fences(lines:List[str])->Tuple[List[bool],bool]:
 b=[]
 a=None
 c=0
 for d in lines:
  ln=d.rstrip("\r\n")
  if a is None:
   m=_OPEN_FENCE_RX.match(ln)
   if m:
    e,_b=m.group(1),m.group(2)
    ch=e[0]
    if not(ch=="`" and "`" in _b):a=ch;c=len(e);b.append(True);continue
   b.append(False)
  else:
   b.append(True)
   _a=re.compile(rf"^ {{0,3}}{re.escape(a)}{{{c},}}\s*$")
   if _a.match(ln):a=None;c=0
 return b,(a is not None)
def split_h2_sections(text:str)->Tuple[List[str],List[Tuple[int,str,List[str]]],bool]:
 _a=text.splitlines(keepends=True)
 _b,_c=annotate_fences(_a)
 a=[]
 b=[]
 c=None
 d=[]
 for e,(ln,_e)in enumerate(zip(_a,_b)):
  _d=ln.rstrip('\r\n')
  if not _e and _H2_RX.match(_d):
   if c is not None:b.append((c[0],c[1],d))
   c=(e+1,ln)
   d=[]
  elif c is None:a.append(ln)
  else:d.append(ln)
 if c is not None:b.append((c[0],c[1],d))
 return(a,b,_c)
def extract_start_here_heading_and_body(text:str)->Tuple[Optional[str],Optional[str]]:
 _g,_b,_c=split_h2_sections(text)
 for _d,_e,_f in _b:
  _a=_e.rstrip("\r\n")
  if _START_HERE_H2_RX.match(_a):return _a,"".join(_f).strip(NL)
 return None,None
def extract_start_here_fenced(text:str)->Optional[str]:_b,_a=extract_start_here_heading_and_body(text);return _a
def project_bloat_info(path:str|Path,text:Optional[str]=None,max_sync_parse_bytes:Optional[int]=None)->Optional[Dict[str,Any]]:
 p=Path(path)
 if p.name.endswith(' - History.md'):return None
 try:
  if text is None:
   st=p.stat()
   _a=st.st_size
   if max_sync_parse_bytes is not None and _a>max_sync_parse_bytes:
    if _a>BLOAT_MAX_BYTES:return{'topic':p.stem,'path':str(p),'bytes':_a,'size_human':wbclean.format_bytes(_a),'start_here_lines':0,'lines_deferred':True}
    return None
   _b=p.read_bytes()
   _a=len(_b)
   text=_b.decode('utf-8',errors='replace')
  else:_a=len(text.encode('utf-8'))
 except OSError:return None
 _pre,sections,unclosed=split_h2_sections(text)
 sh_matches=[(lno,head,body)for lno,head,body in sections if _START_HERE_H2_RX.match(head.rstrip('\r\n'))]
 a=''.join(sh_matches[0][2]).strip(NL)if sh_matches else None
 _c=len([ln for ln in a.splitlines()if ln.strip()])if a else 0
 if _a<=BLOAT_MAX_BYTES and _c<=BLOAT_MAX_START_HERE_LINES:return None
 if not unclosed and not sh_matches:return None
 if not unclosed and len(sh_matches)==1 and _c<=BLOAT_MAX_START_HERE_LINES:
  _lno,_head,body_lines=sh_matches[0]
  _style,blocks,err=_parse_start_here_blocks(body_lines,_lno)
  if err is None:
   if not blocks:return None
   newest_date=blocks[0][0]
   if not any((d_str!=newest_date for d_str,_blk in blocks)):return None
 return{'topic':p.stem,'path':str(p),'bytes':_a,'size_human':wbclean.format_bytes(_a),'start_here_lines':_c,'lines_deferred':False}
def _parse_start_here_blocks(body_lines,base_lineno):
 _a,_c=annotate_fences(body_lines)
 if _c:return(None,[],"unclosed code fence inside '## Next session (start here)'")
 h=None
 f=[]
 c=None
 b=[]
 for _f,(ln,_g)in enumerate(zip(body_lines,_a),1):
  g=base_lineno+_f
  e=ln.rstrip('\r\n')
  if _g:
   if c is None:return(None,[],f"line {g}: code fence appears before first dated block in '## Next session (start here)'")
   b.append(ln)
   continue
  if not e.strip():
   if c is not None:b.append(ln)
   continue
  j=_SUBHEAD_BLOCK_RX.match(e)
  _d=_TOP_BULLET_DATED_RX.match(e)
  if j:
   if h=='bullet':return(None,[],f"line {g}: mixed '###' subheading with dated list items in '## Next session (start here)'")
   _e=[d for d in _ISO_DATE_RX.findall(_strip_link_destinations(j.group(1)))if _is_valid_iso_date(d)]
   if not _e:return(None,[],f"line {g}: undated '###' subheading in '## Next session (start here)': {e[:80]!r}")
   if len(set(_e))>1:return(None,[],f"line {g}: ambiguous multiple dates {_e} in '###' subheading: {e[:80]!r}")
   h='subheading'
   if c is not None:f.append((c,b))
   c=_e[0]
   b=[ln]
   continue
  if _d:
   k=_d.group(1)
   if not _is_valid_iso_date(k):return(None,[],f'line {g}: invalid ISO date {k!r}')
   if h=='subheading':assert c is not None;b.append(ln);continue
   m=[d for d in _ISO_DATE_RX.findall(_strip_link_destinations(e))if _is_valid_iso_date(d)]
   if len(set(m))>1:return(None,[],f"line {g}: ambiguous multiple dates {m} in dated list item: {e[:80]!r}")
   h='bullet'
   if c is not None:f.append((c,b))
   c=k
   b=[ln]
   continue
  if c is None:return(None,[],f"line {g}: undated leading content in '## Next session (start here)': {e[:80]!r}")
  if h=='bullet':
   if not(e.startswith(' ')or e.startswith('\t')):return(None,[],f"line {g}: undated top-level item in '## Next session (start here)': {e[:80]!r}")
   b.append(ln)
  else:b.append(ln)
 if c is not None:f.append((c,b))
 if not f:return(h,[],None)
 a=[]
 for k,_h in f:_b=''.join(_h).strip(NL)+NL;a.append((k,_b))
 for i in range(len(a)-1):
  if a[i][0]<a[i+1][0]:return(None,[],f"chronological ambiguity in '## Next session (start here)': older date {a[i][0]} appears above newer date {a[i+1][0]}")
 return(h,a,None)
def _sha256_optional_file(path):
 if not path.exists():return None
 if path.is_symlink()or not path.is_file():return 'NON_REGULAR'
 return hashlib.sha256(path.read_bytes()).hexdigest()
class _ConcurrentVaultEditError(Exception):pass
def _write_fsync_replace(target,data,default_mode=384,expected_before_sha='__UNSET__',extra_verify=None,_mid_stage_hook=None):
 a=target.parent
 _a=default_mode
 if target.exists()and(not target.is_symlink()):
  try:_a=target.lstat().st_mode&511
  except OSError:_a=default_mode
 fd,_b=tempfile.mkstemp(prefix=f'.{target.name}.',suffix='.tmp',dir=str(a))
 b=Path(_b)
 try:
  try:os.fchmod(fd,384);wbconf.write_all_bytes(fd,data);os.fsync(fd);os.fchmod(fd,_a)
  finally:os.close(fd)
  if _mid_stage_hook is not None:_mid_stage_hook()
  if expected_before_sha!='__UNSET__' and _sha256_optional_file(target)!=expected_before_sha:raise _ConcurrentVaultEditError(f'{target.name} changed concurrently during staging')
  if extra_verify is not None and _sha256_optional_file(extra_verify[0])!=extra_verify[1]:raise _ConcurrentVaultEditError(f'{extra_verify[0].name} changed concurrently during staging')
  os.replace(b,target)
  wbconf.fsync_dir(a,strict=True)
 finally:
  if os.path.lexists(b):b.unlink(missing_ok=True)
@contextmanager
def _hold_compact_lock(projects_dir:Path)->Iterator[None]:
 a=projects_dir/".vault-compact.lock"
 fd=os.open(str(a),os.O_RDWR|os.O_CREAT,0o600)
 try:
  if fcntl is not None:fcntl.flock(fd,fcntl.LOCK_EX)
  yield
 finally:
  if fcntl is not None:
   try:fcntl.flock(fd,fcntl.LOCK_UN)
   except OSError:pass
  try:os.close(fd)
  except OSError:pass
def _resolve_topic_file(projects_dir:Path,topic:str)->Optional[Path]:
 b=(topic or "").strip()
 if not b or "\x00" in b or "/" in b or "\\" in b or b in(".",".."):return None
 a=b[:-3]if b.endswith(".md")else b
 if not a or a in(".","..")or a.endswith(" - History"):return None
 _a=os.path.realpath(projects_dir)
 _b=projects_dir/f"{a}.md"
 if _b.is_file()and not _b.is_symlink():
  if os.path.realpath(_b).startswith(_a+os.sep):return _b
 c=a.lower()
 for _c in sorted(projects_dir.glob("*.md")):
  if _c.name.endswith(" - History.md")or _c.is_symlink():continue
  if _c.stem.lower()==c and os.path.realpath(_c).startswith(_a+os.sep):return _c
 return None
def _existing_history_block_digests(existing_hist_text):
 if not existing_hist_text or not existing_hist_text.strip():return(set(),None)
 _i,_c,_e=split_h2_sections(existing_hist_text)
 if _e:return(set(),'unclosed Markdown code fence in existing History.md')
 _b=set()
 for _f,_g,a in _c:
  if _g.rstrip('\r\n').strip()=='## Archived Next-Session Blocks':
   if not any((ln.strip()for ln in a)):continue
   b,_a,c=_parse_start_here_blocks(a,_f)
   if c:return(set(),f"existing '## Archived Next-Session Blocks' is structurally ambiguous ({c})")
   for _d,_h in _a:_b.add(hashlib.sha256(_h.strip().encode('utf-8')).hexdigest())
 return(_b,None)
def _build_updated_history(topic_name,existing_hist_text,archived_blocks,source_style=None):
 _o=f'# {topic_name} - History{NL}{NL}## Archived Next-Session Blocks{NL}'
 _c=existing_hist_text if existing_hist_text and existing_hist_text.strip()else _o
 _t,f,_k=split_h2_sections(_c)
 if _k:return(None,'unclosed Markdown code fence in existing History.md')
 _a=[i for i,(o,p,n)in enumerate(f)if p.rstrip('\r\n').strip()=='## Archived Next-Session Blocks']
 if len(_a)>1:return(None,"multiple '## Archived Next-Session Blocks' sections in History.md")
 a=[]
 if len(_a)==1:
  _p,_u,j=f[_a[0]]
  if any((ln.strip()for ln in j)):
   g,_h,k=_parse_start_here_blocks(j,_p)
   if k:return(None,f"existing '## Archived Next-Session Blocks' is structurally ambiguous ({k})")
   if _h and source_style and g and(g!=source_style):return(None,f'incompatible block styles between project page ({source_style}) and History.md ({g})')
   a=_h
 _e=set()
 e=[]
 _i=False
 for _m,_l in a:
  _j=_l.strip()
  if _j:_e.add(hashlib.sha256(_j.encode('utf-8')).hexdigest())
 for _m,_l in archived_blocks:
  _j=_l.strip()
  if not _j:continue
  dg=hashlib.sha256(_j.encode('utf-8')).hexdigest()
  if dg not in _e:_e.add(dg);e.append((_m,_l.rstrip(NL)));_i=True
 if not _i:return(_c if _c.endswith(NL)else _c+NL,None)
 for _m,_l in a:
  if _l.strip():e.append((_m,_l.rstrip(NL)))
 e.sort(key=lambda pair:pair[0],reverse=True)
 _f=(NL+NL).join((b for _d,b in e))+NL
 if len(_a)==1:
  _n=_a[0]
  h=[''.join(_t)]
  for r,(o,p,_x)in enumerate(f):
   h.append(p if p.endswith(NL)else p+NL)
   if r==_n:h.append(NL+_f+NL)
   else:h.append(''.join(_x))
  _g=''.join(h).rstrip(NL)+NL
 else:_g=_c.rstrip(NL)+NL+NL+'## Archived Next-Session Blocks'+NL+NL+_f
 q,_q,_v=split_h2_sections(_g)
 if _v:return(None,'unclosed Markdown code fence in proposed History.md')
 for _w,_r,_s in _q:
  if _r.rstrip('\r\n').strip()=='## Archived Next-Session Blocks':
   _y,c,m=_parse_start_here_blocks(_s,_w)
   if m:return(None,f"combined '## Archived Next-Session Blocks' would be ambiguous ({m})")
   if len(c)!=len(e)or[d for d,_b in c]!=[d for d,_b in e]:return(None,"combined '## Archived Next-Session Blocks' failed block-boundary round-trip check")
 return(_g,None)
def compact_project(vault_dir:str|Path,topic:str,dry_run:bool=False,keep:int=1,_before_write_hook:Optional[Callable[[],None]]=None,_after_history_write_hook:Optional[Callable[[],None]]=None,_mid_history_stage_hook:Optional[Callable[[],None]]=None,_mid_source_stage_hook:Optional[Callable[[],None]]=None,)->Tuple[int,str]:
 d=Path(os.path.expanduser(str(vault_dir)))/"Projects"
 if not d.is_dir()or d.is_symlink():return 2,f"vault-compact: missing Projects directory at {d}"
 _l=nullcontext()if dry_run else _hold_compact_lock(d)
 with _l:
  a=_resolve_topic_file(d,topic)
  if a is None:return 2,f"vault-compact: project page not found for {topic!r} in {d}"
  h=a.stem
  c=d/f"{h} - History.md"
  if c.is_symlink():return 2,f"vault-compact: refused symlinked history file {c}"
  _h=_sha256_optional_file(a)
  _f=_sha256_optional_file(c)
  if _h in(None,"NON_REGULAR")or _f=="NON_REGULAR":return 2,f"vault-compact: non-regular source or history file for {h}"
  k=a.read_bytes()
  try:_m=k.decode("utf-8")
  except UnicodeDecodeError as exc:return 2,f"vault-compact: {a} is not valid UTF-8: {exc}"
  g=None
  if c.exists():
   try:g=c.read_bytes().decode("utf-8")
   except UnicodeDecodeError as exc:return 2,f"vault-compact: {c} is not valid UTF-8: {exc}"
  _n,sections,_o=split_h2_sections(_m)
  if _o:return 2,f"vault-compact: structural ambiguity in {a.name}: unclosed Markdown code fence"
  sh_indices=[i for i,(_lno,head,_body)in enumerate(sections)if _START_HERE_H2_RX.match(head.rstrip("\r\n"))]
  if not sh_indices:return 0,f"vault-compact: {a.name}: no '## Next session (start here)' section found (nothing to do)"
  if len(sh_indices)>1:o=", ".join(str(sections[i][0])for i in sh_indices);return(2,f"vault-compact: structural ambiguity in {a.name}: found {len(sh_indices)} " f"'## Next session (start here)' sections (lines {o}); aborting without changes",)
  _p=sh_indices[0]
  _k,_t,_r=sections[_p]
  _s,blocks,l=_parse_start_here_blocks(_r,_k)
  if l:return 2,f"vault-compact: ambiguity in {a.name}: {l}; aborting without changes"
  if len(blocks)<=1:return 0,f"vault-compact: {a.name} is already compact ({len(blocks)} dated block(s))"
  newest_date=blocks[0][0]
  _i=sum(1 for d_str,_b in blocks if d_str==newest_date)
  _q=max(max(1,int(keep)),_i)
  kept_blocks=blocks[:_q]
  f=blocks[_q:]
  if not f:return 0,f"vault-compact: {a.name} is already compact (all {len(blocks)} block(s) dated {newest_date})"
  _g=NL+(NL+NL).join(b.rstrip(NL)for _d,b in kept_blocks)+NL+NL
  e=["".join(_n)]
  for p,(_lno,head,_u)in enumerate(sections):
   e.append(head)
   if p==_p:e.append(_g)
   else:e.append("".join(_u))
  _j="".join(e)
  j=_j.encode("utf-8")
  _c,m=_build_updated_history(h,g,f,source_style=_s)
  if m or _c is None:return 2,f"vault-compact: ambiguity in {c.name}: {m}; aborting without changes"
  _a=_c.encode("utf-8")
  n=(f"vault-compact: {a.name}: {len(k)}B -> {len(j)}B " f"(kept {len(kept_blocks)} newest block(s) @ {newest_date}, archived {len(f)} older block(s) -> " f"'{c.name}')")
  if dry_run:return 0,f"[dry-run] {n}"
  if _before_write_hook is not None:_before_write_hook()
  if _sha256_optional_file(a)!=_h or _sha256_optional_file(c)!=_f:return 4,f"vault-compact: aborted: {a.name} or {c.name} changed concurrently since snapshot"
  try:
   _write_fsync_replace(c,_a,expected_before_sha=_f,_mid_stage_hook=_mid_history_stage_hook,)
   _e=hashlib.sha256(_a).hexdigest()
   if _after_history_write_hook is not None:_after_history_write_hook()
   _write_fsync_replace(a,j,expected_before_sha=_h,extra_verify=(c,_e),_mid_stage_hook=_mid_source_stage_hook,)
  except _ConcurrentVaultEditError as exc:return 4,f"vault-compact: aborted: {exc}"
  return 0,n
