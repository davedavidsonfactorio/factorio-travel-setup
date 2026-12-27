"""Fenced-code-aware Vault Markdown parser, bloat detector, and crash-safe project compactor.

Stdlib only, Python 3.9+. Used by `bin/vault-compact`, `bin/vault-recall`, and `bin/wb-status`.
"""
from __future__ import annotations;from contextlib import contextmanager,nullcontext;import datetime;import hashlib;import os;import re;import tempfile;from pathlib import Path;from typing import Any,Callable,Dict,Iterator,List,Optional,Tuple
try:import fcntl
except ImportError:fcntl=None
import wbconf;import wbclean;NL=chr(10);BLOAT_MAX_BYTES=25*1024;BLOAT_MAX_START_HERE_LINES=45;_OPEN_FENCE_RX=re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$");_H2_RX=re.compile(r"^## (?!#)(.+)$");_START_HERE_H2_RX=re.compile(r"^##\s+Next session \(start here\)(?:\s|\(|$)",re.IGNORECASE);_SUBHEAD_BLOCK_RX=re.compile(r"^### (?!#)(.*)$");_TOP_BULLET_DATED_RX=re.compile(r"^-\s+(?:\*\*|__|`)*\s*(20\d\d-\d\d-\d\d)\b");_ISO_DATE_RX=re.compile(r"\b(20\d\d-\d\d-\d\d)\b")
def _is_valid_iso_date(s:str)->bool:
 try:datetime.date.fromisoformat(s);return True
 except ValueError:return False
def annotate_fences(lines:List[str])->Tuple[List[bool],bool]:
 is_fenced:List[bool]=[];fence_char:Optional[str]=None;fence_len=0
 for raw in lines:
  ln=raw.rstrip("\r\n")
  if fence_char is None:
   m=_OPEN_FENCE_RX.match(ln)
   if m:
    seq,_b=m.group(1),m.group(2);ch=seq[0]
    if not(ch=="`" and "`" in _b):fence_char=ch;fence_len=len(seq);is_fenced.append(True);continue
   is_fenced.append(False)
  else:
   is_fenced.append(True);_a=re.compile(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}\s*$")
   if _a.match(ln):fence_char=None;fence_len=0
 return is_fenced,(fence_char is not None)
def split_h2_sections(text:str)->Tuple[List[str],List[Tuple[int,str,List[str]]],bool]:
 _a=text.splitlines(keepends=True);_b,_c=annotate_fences(_a);preamble:List[str]=[];sections:List[Tuple[int,str,List[str]]]=[];cur_head:Optional[Tuple[int,str]]=None;cur_body:List[str]=[]
 for idx,(ln,_e)in enumerate(zip(_a,_b)):
  _d=ln.rstrip("\r\n")
  if not _e and _H2_RX.match(_d):
   if cur_head is not None:sections.append((cur_head[0],cur_head[1],cur_body))
   cur_head=(idx+1,ln);cur_body=[]
  else:
   if cur_head is None:preamble.append(ln)
   else:cur_body.append(ln)
 if cur_head is not None:sections.append((cur_head[0],cur_head[1],cur_body))
 return preamble,sections,_c
def extract_start_here_heading_and_body(text:str)->Tuple[Optional[str],Optional[str]]:
 _g,_b,_c=split_h2_sections(text)
 for _d,_e,_f in _b:
  _a=_e.rstrip("\r\n")
  if _START_HERE_H2_RX.match(_a):return _a,"".join(_f).strip(NL)
 return None,None
def extract_start_here_fenced(text:str)->Optional[str]:_b,_a=extract_start_here_heading_and_body(text);return _a
def project_bloat_info(path:str|Path,text:Optional[str]=None,max_sync_parse_bytes:Optional[int]=None,)->Optional[Dict[str,Any]]:
 p=Path(path)
 if p.name.endswith(" - History.md"):return None
 try:
  if text is None:
   st=p.stat();_a=st.st_size
   if max_sync_parse_bytes is not None and _a>max_sync_parse_bytes:
    if _a>BLOAT_MAX_BYTES:return{"topic":p.stem,"path":str(p),"bytes":_a,"size_human":wbclean.format_bytes(_a),"start_here_lines":0,"lines_deferred":True,}
    return None
   _b=p.read_bytes();_a=len(_b);text=_b.decode("utf-8",errors="replace")
  else:_a=len(text.encode("utf-8"))
 except OSError:return None
 sh_body=extract_start_here_fenced(text);_c=len([ln for ln in sh_body.splitlines()if ln.strip()])if sh_body else 0
 if _a>BLOAT_MAX_BYTES or _c>BLOAT_MAX_START_HERE_LINES:return{"topic":p.stem,"path":str(p),"bytes":_a,"size_human":wbclean.format_bytes(_a),"start_here_lines":_c,"lines_deferred":False,}
 return None
def _parse_start_here_blocks(body_lines:List[str],base_lineno:int,)->Tuple[Optional[str],List[Tuple[str,str]],Optional[str]]:
 _a,_c=annotate_fences(body_lines)
 if _c:return None,[],"unclosed code fence inside '## Next session (start here)'"
 style:Optional[str]=None;blocks:List[Tuple[str,List[str]]]=[];cur_date:Optional[str]=None;cur_lines:List[str]=[]
 for _f,(ln,_g)in enumerate(zip(body_lines,_a),1):
  lineno=base_lineno+_f;stripped=ln.rstrip("\r\n")
  if _g:
   if cur_date is None:return None,[],f"line {lineno}: code fence appears before first dated block in '## Next session (start here)'"
   cur_lines.append(ln);continue
  if not stripped.strip():
   if cur_date is not None:cur_lines.append(ln)
   continue
  m_sub=_SUBHEAD_BLOCK_RX.match(stripped);_d=_TOP_BULLET_DATED_RX.match(stripped)
  if m_sub:
   if style=="bullet":return None,[],f"line {lineno}: mixed '###' subheading with dated list items in '## Next session (start here)'"
   _e=[d for d in _ISO_DATE_RX.findall(m_sub.group(1))if _is_valid_iso_date(d)]
   if not _e:return None,[],f"line {lineno}: undated '###' subheading in '## Next session (start here)': {stripped[:80]!r}"
   style="subheading"
   if cur_date is not None:blocks.append((cur_date,cur_lines))
   cur_date=_e[0];cur_lines=[ln];continue
  if _d:
   d_str=_d.group(1)
   if not _is_valid_iso_date(d_str):return None,[],f"line {lineno}: invalid ISO date {d_str!r}"
   if style=="subheading":assert cur_date is not None;cur_lines.append(ln);continue
   style="bullet"
   if cur_date is not None:blocks.append((cur_date,cur_lines))
   cur_date=d_str;cur_lines=[ln];continue
  if cur_date is None:return None,[],f"line {lineno}: undated leading content in '## Next session (start here)': {stripped[:80]!r}"
  if style=="bullet":
   if not(stripped.startswith(" ")or stripped.startswith("\t")):return(None,[],f"line {lineno}: undated top-level item in '## Next session (start here)': {stripped[:80]!r}",)
   cur_lines.append(ln)
  else:cur_lines.append(ln)
 if cur_date is not None:blocks.append((cur_date,cur_lines))
 if not blocks:return style,[],None
 normalized:List[Tuple[str,str]]=[]
 for d_str,_h in blocks:_b="".join(_h).strip(NL)+NL;normalized.append((d_str,_b))
 for i in range(len(normalized)-1):
  if normalized[i][0]<normalized[i+1][0]:return(None,[],f"chronological ambiguity in '## Next session (start here)': older date {normalized[i][0]} " f"appears above newer date {normalized[i+1][0]}",)
 return style,normalized,None
def _sha256_optional_file(path:Path)->Optional[str]:
 if not path.exists():return None
 if path.is_symlink()or not path.is_file():return "NON_REGULAR"
 return hashlib.sha256(path.read_bytes()).hexdigest()
class _ConcurrentVaultEditError(Exception):pass
def _write_fsync_replace(target:Path,data:bytes,default_mode:int=0o600,expected_before_sha:str|None="__UNSET__",extra_verify:Optional[Tuple[Path,Optional[str]]]=None,_mid_stage_hook:Optional[Callable[[],None]]=None,)->None:
 parent=target.parent;_a=default_mode
 if target.exists()and not target.is_symlink():
  try:_a=target.lstat().st_mode&0o777
  except OSError:_a=default_mode
 fd,_b=tempfile.mkstemp(prefix=f".{target.name}.",suffix=".tmp",dir=str(parent));tmp=Path(_b)
 try:
  try:os.fchmod(fd,0o600);wbconf.write_all_bytes(fd,data);os.fsync(fd);os.fchmod(fd,_a)
  finally:os.close(fd)
  if _mid_stage_hook is not None:_mid_stage_hook()
  if expected_before_sha!="__UNSET__" and _sha256_optional_file(target)!=expected_before_sha:raise _ConcurrentVaultEditError(f"{target.name} changed concurrently during staging")
  if extra_verify is not None and _sha256_optional_file(extra_verify[0])!=extra_verify[1]:raise _ConcurrentVaultEditError(f"{extra_verify[0].name} changed concurrently during staging")
  os.replace(tmp,target);wbconf.fsync_dir(parent,strict=True)
 finally:
  if os.path.lexists(tmp):tmp.unlink(missing_ok=True)
@contextmanager
def _hold_compact_lock(projects_dir:Path)->Iterator[None]:
 lock_path=projects_dir/".vault-compact.lock";fd=os.open(str(lock_path),os.O_RDWR|os.O_CREAT,0o600)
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
 raw=(topic or "").strip()
 if not raw or "\x00" in raw or "/" in raw or "\\" in raw or raw in(".",".."):return None
 clean=raw[:-3]if raw.endswith(".md")else raw
 if not clean or clean in(".","..")or clean.endswith(" - History"):return None
 _a=os.path.realpath(projects_dir);_b=projects_dir/f"{clean}.md"
 if _b.is_file()and not _b.is_symlink():
  if os.path.realpath(_b).startswith(_a+os.sep):return _b
 low=clean.lower()
 for _c in sorted(projects_dir.glob("*.md")):
  if _c.name.endswith(" - History.md")or _c.is_symlink():continue
  if _c.stem.lower()==low and os.path.realpath(_c).startswith(_a+os.sep):return _c
 return None
def _existing_history_block_digests(existing_hist_text:Optional[str])->Tuple[set,Optional[str]]:
 if not existing_hist_text or not existing_hist_text.strip():return set(),None
 _i,_c,_e=split_h2_sections(existing_hist_text)
 if _e:return set(),"unclosed Markdown code fence in existing History.md"
 _b=set()
 for _f,_g,body in _c:
  if _g.rstrip("\r\n").strip()=="## Archived Next-Session Blocks":
   if not any(ln.strip()for ln in body):continue
   _st,_a,err=_parse_start_here_blocks(body,_f)
   if err:return set(),f"existing '## Archived Next-Session Blocks' is structurally ambiguous ({err})"
   for _d,_h in _a:_b.add(hashlib.sha256(_h.strip().encode("utf-8")).hexdigest())
 return _b,None
def _build_updated_history(topic_name:str,existing_hist_text:Optional[str],archived_blocks:List[Tuple[str,str]],source_style:Optional[str]=None,)->Tuple[Optional[str],Optional[str]]:
 _o=f"# {topic_name} - History{NL}{NL}## Archived Next-Session Blocks{NL}";_c=existing_hist_text if(existing_hist_text and existing_hist_text.strip())else _o;_t,h_sections,_k=split_h2_sections(_c)
 if _k:return None,"unclosed Markdown code fence in existing History.md"
 _a=[i for i,(_lno,head,_body)in enumerate(h_sections)if head.rstrip("\r\n").strip()=="## Archived Next-Session Blocks"]
 if len(_a)>1:return None,"multiple '## Archived Next-Session Blocks' sections in History.md"
 existing_blocks:List[Tuple[str,str]]=[]
 if len(_a)==1:
  _p,_u,ex_body=h_sections[_a[0]]
  if any(ln.strip()for ln in ex_body):
   ex_style,_h,ex_err=_parse_start_here_blocks(ex_body,_p)
   if ex_err:return None,f"existing '## Archived Next-Session Blocks' is structurally ambiguous ({ex_err})"
   if _h and source_style and ex_style and ex_style!=source_style:return None,f"incompatible block styles between project page ({source_style}) and History.md ({ex_style})"
   existing_blocks=_h
 _e=set();merged_blocks:List[Tuple[str,str]]=[];_i=False
 for _m,_l in existing_blocks:
  _j=_l.strip()
  if _j:_e.add(hashlib.sha256(_j.encode("utf-8")).hexdigest())
 for _m,_l in archived_blocks:
  _j=_l.strip()
  if not _j:continue
  dg=hashlib.sha256(_j.encode("utf-8")).hexdigest()
  if dg not in _e:_e.add(dg);merged_blocks.append((_m,_l.rstrip(NL)));_i=True
 if not _i:return(_c if _c.endswith(NL)else(_c+NL)),None
 for _m,_l in existing_blocks:
  if _l.strip():merged_blocks.append((_m,_l.rstrip(NL)))
 merged_blocks.sort(key=lambda pair:pair[0],reverse=True);_f=(NL+NL).join(b for _d,b in merged_blocks)+NL
 if len(_a)==1:
  _n=_a[0];rebuilt:List[str]=["".join(_t)]
  for idx,(_lno,head,_x)in enumerate(h_sections):
   rebuilt.append(head if head.endswith(NL)else(head+NL))
   if idx==_n:rebuilt.append(NL+_f+NL)
   else:rebuilt.append("".join(_x))
  _g="".join(rebuilt).rstrip(NL)+NL
 else:_g=_c.rstrip(NL)+NL+NL+"## Archived Next-Session Blocks"+NL+NL+_f
 _cp,_q,_v=split_h2_sections(_g)
 if _v:return None,"unclosed Markdown code fence in proposed History.md"
 for _w,_r,_s in _q:
  if _r.rstrip("\r\n").strip()=="## Archived Next-Session Blocks":
   _y,reparsed_blocks,c_err=_parse_start_here_blocks(_s,_w)
   if c_err:return None,f"combined '## Archived Next-Session Blocks' would be ambiguous ({c_err})"
   if len(reparsed_blocks)!=len(merged_blocks)or[d for d,_b in reparsed_blocks]!=[d for d,_b in merged_blocks]:return None,"combined '## Archived Next-Session Blocks' failed block-boundary round-trip check"
 return _g,None
def compact_project(vault_dir:str|Path,topic:str,dry_run:bool=False,keep:int=1,_before_write_hook:Optional[Callable[[],None]]=None,_after_history_write_hook:Optional[Callable[[],None]]=None,_mid_history_stage_hook:Optional[Callable[[],None]]=None,_mid_source_stage_hook:Optional[Callable[[],None]]=None,)->Tuple[int,str]:
 projects_dir=Path(os.path.expanduser(str(vault_dir)))/"Projects"
 if not projects_dir.is_dir()or projects_dir.is_symlink():return 2,f"vault-compact: missing Projects directory at {projects_dir}"
 _l=nullcontext()if dry_run else _hold_compact_lock(projects_dir)
 with _l:
  topic_path=_resolve_topic_file(projects_dir,topic)
  if topic_path is None:return 2,f"vault-compact: project page not found for {topic!r} in {projects_dir}"
  topic_name=topic_path.stem;history_path=projects_dir/f"{topic_name} - History.md"
  if history_path.is_symlink():return 2,f"vault-compact: refused symlinked history file {history_path}"
  _h=_sha256_optional_file(topic_path);_f=_sha256_optional_file(history_path)
  if _h in(None,"NON_REGULAR")or _f=="NON_REGULAR":return 2,f"vault-compact: non-regular source or history file for {topic_name}"
  src_bytes=topic_path.read_bytes()
  try:_m=src_bytes.decode("utf-8")
  except UnicodeDecodeError as exc:return 2,f"vault-compact: {topic_path} is not valid UTF-8: {exc}"
  existing_hist_text:Optional[str]=None
  if history_path.exists():
   try:existing_hist_text=history_path.read_bytes().decode("utf-8")
   except UnicodeDecodeError as exc:return 2,f"vault-compact: {history_path} is not valid UTF-8: {exc}"
  _n,sections,_o=split_h2_sections(_m)
  if _o:return 2,f"vault-compact: structural ambiguity in {topic_path.name}: unclosed Markdown code fence"
  sh_indices=[i for i,(_lno,head,_body)in enumerate(sections)if _START_HERE_H2_RX.match(head.rstrip("\r\n"))]
  if not sh_indices:return 0,f"vault-compact: {topic_path.name}: no '## Next session (start here)' section found (nothing to do)"
  if len(sh_indices)>1:line_list=", ".join(str(sections[i][0])for i in sh_indices);return(2,f"vault-compact: structural ambiguity in {topic_path.name}: found {len(sh_indices)} " f"'## Next session (start here)' sections (lines {line_list}); aborting without changes",)
  _p=sh_indices[0];_k,_t,_r=sections[_p];_s,blocks,ambig_err=_parse_start_here_blocks(_r,_k)
  if ambig_err:return 2,f"vault-compact: ambiguity in {topic_path.name}: {ambig_err}; aborting without changes"
  if len(blocks)<=1:return 0,f"vault-compact: {topic_path.name} is already compact ({len(blocks)} dated block(s))"
  newest_date=blocks[0][0];_i=sum(1 for d_str,_b in blocks if d_str==newest_date);_q=max(max(1,int(keep)),_i);kept_blocks=blocks[:_q];archived_blocks=blocks[_q:]
  if not archived_blocks:return 0,f"vault-compact: {topic_path.name} is already compact (all {len(blocks)} block(s) dated {newest_date})"
  _g=NL+(NL+NL).join(b.rstrip(NL)for _d,b in kept_blocks)+NL+NL;rebuilt_parts:List[str]=["".join(_n)]
  for idx,(_lno,head,_u)in enumerate(sections):
   rebuilt_parts.append(head)
   if idx==_p:rebuilt_parts.append(_g)
   else:rebuilt_parts.append("".join(_u))
  _j="".join(rebuilt_parts);new_src_bytes=_j.encode("utf-8");_c,hist_err=_build_updated_history(topic_name,existing_hist_text,archived_blocks,source_style=_s)
  if hist_err or _c is None:return 2,f"vault-compact: ambiguity in {history_path.name}: {hist_err}; aborting without changes"
  _a=_c.encode("utf-8");summary=(f"vault-compact: {topic_path.name}: {len(src_bytes)}B -> {len(new_src_bytes)}B " f"(kept {len(kept_blocks)} newest block(s) @ {newest_date}, archived {len(archived_blocks)} older block(s) -> " f"'{history_path.name}')")
  if dry_run:return 0,f"[dry-run] {summary}"
  if _before_write_hook is not None:_before_write_hook()
  if _sha256_optional_file(topic_path)!=_h or _sha256_optional_file(history_path)!=_f:return 4,f"vault-compact: aborted: {topic_path.name} or {history_path.name} changed concurrently since snapshot"
  try:
   _write_fsync_replace(history_path,_a,expected_before_sha=_f,_mid_stage_hook=_mid_history_stage_hook,);_e=hashlib.sha256(_a).hexdigest()
   if _after_history_write_hook is not None:_after_history_write_hook()
   _write_fsync_replace(topic_path,new_src_bytes,expected_before_sha=_h,extra_verify=(history_path,_e),_mid_stage_hook=_mid_source_stage_hook,)
  except _ConcurrentVaultEditError as exc:return 4,f"vault-compact: aborted: {exc}"
  return 0,summary
