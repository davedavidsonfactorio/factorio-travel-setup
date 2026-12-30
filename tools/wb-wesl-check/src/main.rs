#![forbid(unsafe_code)]

use std::borrow::Cow;
use std::cell::RefCell;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::fs;
use std::io::{self, Read};
use std::path::PathBuf;

use wesl::sourcemap::SourceMap;
use wesl::syntax::{
    Attribute, GlobalDeclaration, GlobalDeclarationNode, ImportContent, ModulePath, PathOrigin,
    TranslationUnit,
};

const VALIDATOR_WESL_VERSION: &str = "0.6.0";
const VALIDATOR_NAGA_VERSION: &str = "30.0.2";

// ---------------------------------------------------------------------------
// Minimal RFC-8259 JSON parser + writer (zero extra crate dependencies)
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq)]
enum JsonVal {
    Null,
    Bool(bool),
    Int(i64),
    Str(String),
    Arr(Vec<JsonVal>),
    Obj(BTreeMap<String, JsonVal>),
}

impl JsonVal {
    fn as_str(&self) -> Option<&str> {
        match self {
            JsonVal::Str(s) => Some(s.as_str()),
            _ => None,
        }
    }

    fn as_bool(&self) -> Option<bool> {
        match self {
            JsonVal::Bool(b) => Some(*b),
            _ => None,
        }
    }

    fn as_arr(&self) -> Option<&[JsonVal]> {
        match self {
            JsonVal::Arr(a) => Some(a.as_slice()),
            _ => None,
        }
    }

    fn as_obj(&self) -> Option<&BTreeMap<String, JsonVal>> {
        match self {
            JsonVal::Obj(o) => Some(o),
            _ => None,
        }
    }
}

struct JsonParser<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> JsonParser<'a> {
    fn new(input: &'a str) -> Self {
        Self {
            bytes: input.as_bytes(),
            pos: 0,
        }
    }

    fn skip_ws(&mut self) {
        while self.pos < self.bytes.len() {
            match self.bytes[self.pos] {
                b' ' | b'\t' | b'\r' | b'\n' => self.pos += 1,
                _ => break,
            }
        }
    }

    fn peek(&mut self) -> Option<u8> {
        self.skip_ws();
        self.bytes.get(self.pos).copied()
    }

    fn parse_all(&mut self) -> Result<JsonVal, String> {
        let val = self.parse_value()?;
        self.skip_ws();
        if self.pos != self.bytes.len() {
            return Err(format!("trailing bytes in JSON at offset {}", self.pos));
        }
        Ok(val)
    }

    fn parse_value(&mut self) -> Result<JsonVal, String> {
        let Some(b) = self.peek() else {
            return Err("unexpected end of JSON".to_string());
        };
        match b {
            b'n' => self.parse_literal(b"null", JsonVal::Null),
            b't' => self.parse_literal(b"true", JsonVal::Bool(true)),
            b'f' => self.parse_literal(b"false", JsonVal::Bool(false)),
            b'"' => self.parse_string().map(JsonVal::Str),
            b'[' => self.parse_array(),
            b'{' => self.parse_object(),
            b'-' | b'0'..=b'9' => self.parse_number(),
            _ => Err(format!("unexpected JSON token byte 0x{b:02x} at {}", self.pos)),
        }
    }

    fn parse_literal(&mut self, lit: &[u8], out: JsonVal) -> Result<JsonVal, String> {
        if self.bytes.get(self.pos..self.pos + lit.len()) == Some(lit) {
            self.pos += lit.len();
            Ok(out)
        } else {
            Err(format!("invalid JSON literal at offset {}", self.pos))
        }
    }

    fn parse_hex4(&mut self) -> Result<u16, String> {
        let Some(slice) = self.bytes.get(self.pos..self.pos + 4) else {
            return Err("truncated \\uXXXX escape".to_string());
        };
        self.pos += 4;
        let s = std::str::from_utf8(slice).map_err(|_| "non-ASCII \\uXXXX escape".to_string())?;
        u16::from_str_radix(s, 16).map_err(|_| format!("invalid \\u{s} escape"))
    }

    fn parse_string(&mut self) -> Result<String, String> {
        self.skip_ws();
        if self.bytes.get(self.pos) != Some(&b'"') {
            return Err(format!("expected '\"' at offset {}", self.pos));
        }
        self.pos += 1;
        let mut out = String::new();
        while self.pos < self.bytes.len() {
            let b = self.bytes[self.pos];
            if b == b'"' {
                self.pos += 1;
                return Ok(out);
            }
            if b == b'\\' {
                self.pos += 1;
                let Some(&esc) = self.bytes.get(self.pos) else {
                    return Err("unterminated JSON string escape".to_string());
                };
                self.pos += 1;
                match esc {
                    b'"' => out.push('"'),
                    b'\\' => out.push('\\'),
                    b'/' => out.push('/'),
                    b'b' => out.push('\u{0008}'),
                    b'f' => out.push('\u{000c}'),
                    b'n' => out.push('\n'),
                    b'r' => out.push('\r'),
                    b't' => out.push('\t'),
                    b'u' => {
                        let hi = self.parse_hex4()?;
                        let cp = if (0xD800..=0xDBFF).contains(&hi) {
                            if self.bytes.get(self.pos..self.pos + 2) != Some(b"\\u") {
                                return Err("unpaired UTF-16 high surrogate".to_string());
                            }
                            self.pos += 2;
                            let lo = self.parse_hex4()?;
                            if !(0xDC00..=0xDFFF).contains(&lo) {
                                return Err("invalid UTF-16 low surrogate".to_string());
                            }
                            0x10000 + (((hi as u32 - 0xD800) << 10) | (lo as u32 - 0xDC00))
                        } else {
                            hi as u32
                        };
                        let ch = char::from_u32(cp)
                            .ok_or_else(|| format!("invalid Unicode scalar U+{cp:04X}"))?;
                        out.push(ch);
                    }
                    _ => return Err(format!("invalid escape \\{}", esc as char)),
                }
            } else {
                let start = self.pos;
                while self.pos < self.bytes.len()
                    && self.bytes[self.pos] != b'"'
                    && self.bytes[self.pos] != b'\\'
                {
                    self.pos += 1;
                }
                let chunk = std::str::from_utf8(&self.bytes[start..self.pos])
                    .map_err(|e| format!("invalid UTF-8 in JSON string: {e}"))?;
                out.push_str(chunk);
            }
        }
        Err("unterminated JSON string".to_string())
    }

    fn parse_number(&mut self) -> Result<JsonVal, String> {
        let start = self.pos;
        if self.bytes.get(self.pos) == Some(&b'-') {
            self.pos += 1;
        }
        while let Some(&b) = self.bytes.get(self.pos) {
            if b.is_ascii_digit() {
                self.pos += 1;
            } else {
                break;
            }
        }
        if matches!(self.bytes.get(self.pos), Some(b'.' | b'e' | b'E')) {
            return Err(format!("floating-point JSON numbers unsupported at {start}"));
        }
        let s = std::str::from_utf8(&self.bytes[start..self.pos])
            .map_err(|_| "invalid number UTF-8".to_string())?;
        let n = s
            .parse::<i64>()
            .map_err(|e| format!("invalid integer {s:?}: {e}"))?;
        Ok(JsonVal::Int(n))
    }

    fn parse_array(&mut self) -> Result<JsonVal, String> {
        self.pos += 1; // '['
        let mut items = Vec::new();
        if self.peek() == Some(b']') {
            self.pos += 1;
            return Ok(JsonVal::Arr(items));
        }
        loop {
            items.push(self.parse_value()?);
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b']') => {
                    self.pos += 1;
                    return Ok(JsonVal::Arr(items));
                }
                _ => return Err(format!("expected ',' or ']' at offset {}", self.pos)),
            }
        }
    }

    fn parse_object(&mut self) -> Result<JsonVal, String> {
        self.pos += 1; // '{'
        let mut map = BTreeMap::new();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            return Ok(JsonVal::Obj(map));
        }
        loop {
            let key = self.parse_string()?;
            if self.peek() != Some(b':') {
                return Err(format!("expected ':' after key {key:?} at {}", self.pos));
            }
            self.pos += 1;
            let val = self.parse_value()?;
            map.insert(key, val);
            match self.peek() {
                Some(b',') => self.pos += 1,
                Some(b'}') => {
                    self.pos += 1;
                    return Ok(JsonVal::Obj(map));
                }
                _ => return Err(format!("expected ',' or '}}' at offset {}", self.pos)),
            }
        }
    }
}

fn write_json_str(s: &str, out: &mut String) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{0008}' => out.push_str("\\b"),
            '\u{000c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn write_json(val: &JsonVal, out: &mut String) {
    match val {
        JsonVal::Null => out.push_str("null"),
        JsonVal::Bool(true) => out.push_str("true"),
        JsonVal::Bool(false) => out.push_str("false"),
        JsonVal::Int(n) => out.push_str(&n.to_string()),
        JsonVal::Str(s) => write_json_str(s, out),
        JsonVal::Arr(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_json(item, out);
            }
            out.push(']');
        }
        JsonVal::Obj(map) => {
            out.push('{');
            for (i, (k, v)) in map.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_json_str(k, out);
                out.push(':');
                write_json(v, out);
            }
            out.push('}');
        }
    }
}

// ---------------------------------------------------------------------------
// Preprocessor guard (`#define_import_path` + `naga_oil` `#ifdef` rejection)
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
struct DirectiveHit {
    line: usize,
    column: usize,
    directive: String,
}

/// Strip `#define_import_path <path>` lines (preserving 1:1 line numbering)
/// and fail closed if any untranslated `naga_oil` preprocessor directive is present.
fn preprocess_shader_source(
    raw: &str,
    allow_define_import_path: bool,
) -> Result<(String, Option<String>), DirectiveHit> {
    let mut custom_import_path: Option<String> = None;
    let mut out_lines: Vec<Cow<'_, str>> = Vec::new();
    let mut in_block_comment = false;

    for (idx, line) in raw.split('\n').enumerate() {
        let line_no = idx + 1;
        let bytes = line.as_bytes();
        let mut i = 0usize;
        let mut first_non_ws_outside_comment: Option<usize> = None;

        while i < bytes.len() {
            if in_block_comment {
                if i + 1 < bytes.len() && bytes[i] == b'*' && bytes[i + 1] == b'/' {
                    in_block_comment = false;
                    i += 2;
                } else {
                    i += 1;
                }
            } else if i + 1 < bytes.len() && bytes[i] == b'/' && bytes[i + 1] == b'*' {
                in_block_comment = true;
                i += 2;
            } else if i + 1 < bytes.len() && bytes[i] == b'/' && bytes[i + 1] == b'/' {
                break;
            } else {
                if !bytes[i].is_ascii_whitespace() && first_non_ws_outside_comment.is_none() {
                    first_non_ws_outside_comment = Some(i);
                }
                i += 1;
            }
        }

        if let Some(hash_idx) = first_non_ws_outside_comment
            && bytes[hash_idx] == b'#'
        {
            let tail = line[hash_idx + 1..].trim_start();
            let kw_end = tail
                .find(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
                .unwrap_or(tail.len());
            let kw = &tail[..kw_end];
            if kw == "define_import_path" && allow_define_import_path {
                let target = tail[kw_end..]
                    .split("//")
                    .next()
                    .unwrap_or("")
                    .trim()
                    .trim_end_matches(';');
                if !target.is_empty() {
                    custom_import_path = Some(target.to_string());
                }
                out_lines.push(Cow::Owned(format!("// {line}")));
                continue;
            }
            if matches!(
                kw,
                "ifdef"
                    | "ifndef"
                    | "endif"
                    | "else"
                    | "elif"
                    | "import"
                    | "define"
                    | "define_import_path"
            ) {
                return Err(DirectiveHit {
                    line: line_no,
                    column: hash_idx + 1,
                    directive: format!("#{kw}"),
                });
            }
        }

        out_lines.push(Cow::Borrowed(line));
    }

    Ok((out_lines.join("\n"), custom_import_path))
}

// ---------------------------------------------------------------------------
// Bevy 0.20 + WESL 0.6 Module Resolver & Import Graph Scanner
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
struct UpstreamEntry {
    fs_path: PathBuf,
    display_name: String,
}

#[derive(Clone, Debug)]
struct LocalShader {
    rel: String,
    repo_rel: String,
    components: Vec<String>,
    source: String,
    tu: Option<TranslationUnit>,
    explicit_entry_points: Option<Vec<String>>,
    is_explicit_library: bool,
    specializations: Vec<BTreeMap<String, JsonVal>>,
}

struct BevyWeslResolver<'a> {
    local_by_path: &'a HashMap<ModulePath, usize>,
    locals: &'a [LocalShader],
    upstream_by_path: &'a HashMap<ModulePath, UpstreamEntry>,
    upstream_cache: RefCell<HashMap<PathBuf, String>>,
    directive_error: RefCell<Option<(String, DirectiveHit)>>,
    constants_source: &'a str,
}

impl<'a> BevyWeslResolver<'a> {
    fn canonicalize_pkg_origin(module_path: &ModulePath) -> ModulePath {
        match &module_path.origin {
            PathOrigin::Package(pkg) if pkg.contains('/') => ModulePath {
                origin: PathOrigin::Package(pkg.rsplit('/').next().unwrap_or(pkg).to_string()),
                components: module_path.components.clone(),
            },
            _ => module_path.clone(),
        }
    }
}

impl wesl::Resolver for BevyWeslResolver<'_> {
    fn resolve_source(&self, module_path: &ModulePath) -> Result<Cow<'_, str>, wesl::error::ResolveError> {
        let canon = self.canonical_path(module_path);
        if canon.origin == PathOrigin::Package("constants".to_string()) && canon.components.is_empty() {
            return Ok(Cow::Borrowed(self.constants_source));
        }
        if let Some(&local_idx) = self.local_by_path.get(&canon) {
            return Ok(Cow::Borrowed(self.locals[local_idx].source.as_str()));
        }
        if let Some(up) = self.upstream_by_path.get(&canon) {
            if let Some(cached) = self.upstream_cache.borrow().get(&up.fs_path) {
                return Ok(Cow::Owned(cached.clone()));
            }
            let raw = fs::read_to_string(&up.fs_path).map_err(wesl::error::ResolveError::Io)?;
            match preprocess_shader_source(&raw, true) {
                Ok((cleaned, _)) => {
                    self.upstream_cache
                        .borrow_mut()
                        .insert(up.fs_path.clone(), cleaned.clone());
                    return Ok(Cow::Owned(cleaned));
                }
                Err(hit) => {
                    *self.directive_error.borrow_mut() = Some((up.display_name.clone(), hit.clone()));
                    return Err(wesl::error::ResolveError::ModuleNotFound(
                        canon,
                        format!(
                            "untranslated naga_oil directive `{}` at {}:{}",
                            hit.directive, up.display_name, hit.line
                        ),
                    ));
                }
            }
        }
        Err(wesl::error::ResolveError::ModuleNotFound(
            canon,
            "no local or locked cargo-metadata shader registered for this module path".to_string(),
        ))
    }

    fn canonical_path(&self, module_path: &ModulePath) -> ModulePath {
        Self::canonicalize_pkg_origin(module_path)
    }

    fn display_name(&self, module_path: &ModulePath) -> Option<String> {
        let canon = self.canonical_path(module_path);
        if canon.origin == PathOrigin::Package("constants".to_string()) && canon.components.is_empty() {
            return Some("<constants>".to_string());
        }
        if let Some(&local_idx) = self.local_by_path.get(&canon) {
            return Some(self.locals[local_idx].repo_rel.clone());
        }
        self.upstream_by_path
            .get(&canon)
            .map(|u| u.display_name.clone())
    }
}

fn collect_tu_declared_names(decls: &[GlobalDeclarationNode], out: &mut BTreeSet<String>) {
    for decl in decls {
        match &**decl {
            GlobalDeclaration::Declaration(d) => {
                out.insert(d.ident.to_string());
            }
            GlobalDeclaration::TypeAlias(a) => {
                out.insert(a.ident.to_string());
            }
            GlobalDeclaration::Struct(s) => {
                out.insert(s.ident.to_string());
            }
            GlobalDeclaration::Function(f) => {
                out.insert(f.ident.to_string());
            }
            GlobalDeclaration::Compound(c) => {
                collect_tu_declared_names(&c.body, out);
            }
            _ => {}
        }
    }
}

fn find_import_token_line(source: &str, needle: &str) -> (usize, usize) {
    for (idx, line) in source.split('\n').enumerate() {
        let trimmed = line.trim_start();
        if trimmed.starts_with("//") {
            continue;
        }
        if let Some(col) = line.find(needle) {
            return (idx + 1, col + 1);
        }
    }
    (1, 1)
}

fn verify_active_imports(
    tu: &TranslationUnit,
    source: &str,
    self_mp: &ModulePath,
    repo_rel: &str,
    features: &wesl::Features,
    resolver: &BevyWeslResolver<'_>,
) -> Result<(), (usize, usize, String)> {
    use wesl::Resolver as _;

    let mut active_tu = tu.clone();
    if wesl::pass::condcomp(&mut active_tu, features).is_err() {
        // Let `wesl::compile` report structured condcomp errors.
        return Ok(());
    }
    let flat = wesl::pass::flatten_imports(&active_tu.imports, self_mp);
    // Deterministic iteration order for stable diagnostics
    let mut items: Vec<_> = flat.values().collect();
    items.sort_by(|a, b| {
        (a.path.to_string(), a.ident.to_string()).cmp(&(b.path.to_string(), b.ident.to_string()))
    });

    for item in items {
        let mut sub_mod = item.path.clone();
        sub_mod.push(&item.ident.to_string());
        if resolver.resolve_source(&sub_mod).is_ok() {
            // Module-alias import (e.g. `import bevy_pbr::render::mesh_functions;`)
            continue;
        }
        match resolver.resolve_source(&item.path) {
            Ok(target_src) => {
                if let Ok(mut target_tu) = target_src.parse::<TranslationUnit>()
                    && wesl::pass::condcomp(&mut target_tu, features).is_ok()
                {
                    let mut declared = BTreeSet::new();
                    collect_tu_declared_names(&target_tu.global_declarations, &mut declared);
                    let reexports = wesl::pass::flatten_imports(&target_tu.imports, &item.path);
                    for k in reexports.keys() {
                        declared.insert(k.to_string());
                    }
                    let want = item.ident.to_string();
                    if !declared.contains(&want) {
                        let canon = resolver.canonical_path(&item.path);
                        let (line, col) = find_import_token_line(source, &want);
                        return Err((
                            line,
                            col,
                            format!(
                                "{repo_rel}:{line}:{col}: unresolved import `{canon}::{want}`: module `{canon}` has no declaration `{want}`"
                            ),
                        ));
                    }
                }
            }
            Err(_) => {
                let canon = resolver.canonical_path(&item.path);
                let fallback_ident = item.ident.to_string();
                let needle = canon
                    .components
                    .last()
                    .map(String::as_str)
                    .unwrap_or(fallback_ident.as_str());
                let (line, col) = find_import_token_line(source, needle);
                return Err((
                    line,
                    col,
                    format!(
                        "{repo_rel}:{line}:{col}: unresolved import `{canon}::{}`: module `{canon}` not found",
                        item.ident
                    ),
                ));
            }
        }
    }
    Ok(())
}

fn collect_tu_entry_points(decls: &[GlobalDeclarationNode], out: &mut Vec<String>) {
    for decl in decls {
        match &**decl {
            GlobalDeclaration::Function(f) => {
                let is_ep = f.attributes.iter().any(|attr| {
                    matches!(
                        &**attr,
                        Attribute::Vertex | Attribute::Fragment | Attribute::Compute
                    )
                });
                if is_ep {
                    let name = f.ident.to_string();
                    if !out.contains(&name) {
                        out.push(name);
                    }
                }
            }
            GlobalDeclaration::Compound(c) => {
                collect_tu_entry_points(&c.body, out);
            }
            _ => {}
        }
    }
}

fn scan_local_dependencies(
    tu: &TranslationUnit,
    source: &str,
    self_module_path: &ModulePath,
    package_name: &str,
    local_by_path: &HashMap<ModulePath, usize>,
    self_idx: usize,
) -> BTreeSet<usize> {
    fn leaves(content: &ImportContent, path: ModulePath, out: &mut Vec<ModulePath>) {
        match content {
            ImportContent::Item(item) => {
                let mut full = path.clone();
                full.push(&item.ident.to_string());
                out.push(path);
                out.push(full);
            }
            ImportContent::Collection(collection) => {
                for import in collection {
                    let next = path.clone().join(import.path.iter().cloned());
                    leaves(&import.content, next, out);
                }
            }
        }
    }

    let mut candidates: Vec<ModulePath> = Vec::new();
    for statement in &tu.imports {
        match &statement.path {
            Some(import_path) => {
                let joined = self_module_path.join_path(import_path);
                leaves(&statement.content, joined, &mut candidates);
            }
            None => {
                if let ImportContent::Collection(collection) = &statement.content {
                    for import in collection {
                        let mut comps = import.path.iter().cloned();
                        if let Some(pkg) = comps.next() {
                            let mp = ModulePath::new(PathOrigin::Package(pkg), comps.collect());
                            leaves(&import.content, mp, &mut candidates);
                        }
                    }
                }
            }
        }
    }

    // Also detect inline module-qualified references (`cinderloom::lib::fn(...)` or `package::lib::fn(...)`)
    // without a top-level `import` statement.
    let bytes = source.as_bytes();
    let mut pos = 0usize;
    while pos < bytes.len() {
        let b = bytes[pos];
        if b.is_ascii_alphabetic() || b == b'_' {
            let start = pos;
            let mut segs: Vec<&str> = Vec::new();
            loop {
                let seg_start = pos;
                while pos < bytes.len()
                    && (bytes[pos].is_ascii_alphanumeric() || bytes[pos] == b'_')
                {
                    pos += 1;
                }
                if pos > seg_start
                    && let Ok(seg) = std::str::from_utf8(&bytes[seg_start..pos])
                {
                    segs.push(seg);
                }
                if pos + 1 < bytes.len() && bytes[pos] == b':' && bytes[pos + 1] == b':' {
                    pos += 2;
                } else {
                    break;
                }
            }
            if segs.len() >= 2 && pos > start {
                let first = segs[0];
                if first == package_name || first == "package" {
                    // Check all non-empty prefixes `segs[1..k]` as module candidates
                    for end_k in 2..=segs.len() {
                        let comps: Vec<String> =
                            segs[1..end_k].iter().map(|s| (*s).to_string()).collect();
                        candidates.push(ModulePath::new(
                            PathOrigin::Package(package_name.to_string()),
                            comps,
                        ));
                    }
                } else if first == "super" {
                    let mut up = 0usize;
                    while up < segs.len() && segs[up] == "super" {
                        up += 1;
                    }
                    if self_module_path.components.len() >= up {
                        let base_len = self_module_path.components.len() - up;
                        for end_k in (up + 1)..=segs.len() {
                            let mut comps = self_module_path.components[..base_len].to_vec();
                            comps.extend(segs[up..end_k].iter().map(|s| (*s).to_string()));
                            candidates.push(ModulePath::new(self_module_path.origin.clone(), comps));
                        }
                    }
                }
            }
        } else {
            pos += 1;
        }
    }

    let mut deps = BTreeSet::new();
    for mp in candidates {
        let canon = BevyWeslResolver::canonicalize_pkg_origin(&mp);
        if let Some(&target_idx) = local_by_path.get(&canon)
            && target_idx != self_idx
        {
            deps.insert(target_idx);
        }
    }
    deps
}

// ---------------------------------------------------------------------------
// Source-location mapper (WGSL byte offset -> originating WESL file:line:col)
// ---------------------------------------------------------------------------

fn byte_offset_to_line_col(source: &str, byte_offset: usize) -> (usize, usize) {
    let clamped = byte_offset.min(source.len());
    let prefix = &source[..clamped];
    let line = prefix.bytes().filter(|&b| b == b'\n').count() + 1;
    let line_start = prefix.rfind('\n').map(|p| p + 1).unwrap_or(0);
    let col = clamped.saturating_sub(line_start) + 1;
    (line, col)
}

#[derive(Clone, Debug)]
struct TopDeclSpan {
    ident: String,
    start_byte: usize,
    end_byte: usize,
    start_line: usize,
}

fn scan_wgsl_top_decls(wgsl: &str) -> Vec<TopDeclSpan> {
    let mut out: Vec<TopDeclSpan> = Vec::new();
    let mut brace_depth: i32 = 0;
    let mut paren_depth: i32 = 0;
    let mut byte_cursor = 0usize;

    for (idx, line) in wgsl.split('\n').enumerate() {
        let line_no = idx + 1;
        if brace_depth == 0 && paren_depth == 0 {
            let trimmed = line.trim_start();
            let ident_opt = extract_decl_ident_from_line(trimmed);
            if let Some(ident) = ident_opt {
                if let Some(prev) = out.last_mut() {
                    prev.end_byte = byte_cursor;
                }
                out.push(TopDeclSpan {
                    ident,
                    start_byte: byte_cursor,
                    end_byte: wgsl.len(),
                    start_line: line_no,
                });
            }
        }
        for b in line.bytes() {
            match b {
                b'{' => brace_depth += 1,
                b'}' => brace_depth = (brace_depth - 1).max(0),
                b'(' => paren_depth += 1,
                b')' => paren_depth = (paren_depth - 1).max(0),
                _ => {}
            }
        }
        byte_cursor += line.len() + 1;
    }
    out
}

fn extract_decl_ident_from_line(mut s: &str) -> Option<String> {
    // Strip leading `@attr(...)` or `@attr` annotations on the same line
    while s.starts_with('@') {
        s = &s[1..];
        let kw_end = s
            .find(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
            .unwrap_or(s.len());
        s = s[kw_end..].trim_start();
        if s.starts_with('(') {
            let mut depth = 0i32;
            let mut end_idx = None;
            for (i, ch) in s.char_indices() {
                if ch == '(' {
                    depth += 1;
                } else if ch == ')' {
                    depth -= 1;
                    if depth == 0 {
                        end_idx = Some(i + 1);
                        break;
                    }
                }
            }
            s = s[end_idx?..].trim_start();
        }
    }

    for kw in ["fn ", "struct ", "const ", "override ", "alias "] {
        if let Some(rest) = s.strip_prefix(kw) {
            let rest = rest.trim_start();
            let end = rest
                .find(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
                .unwrap_or(rest.len());
            if end > 0 {
                return Some(rest[..end].to_string());
            }
        }
    }
    if let Some(mut rest) = s.strip_prefix("var") {
        rest = rest.trim_start();
        if rest.starts_with('<')
            && let Some(gt) = rest.find('>')
        {
            rest = rest[gt + 1..].trim_start();
        }
        let end = rest
            .find(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
            .unwrap_or(rest.len());
        if end > 0 {
            return Some(rest[..end].to_string());
        }
    }
    None
}

fn unmangle_identifiers_in_line(
    line: &str,
    sourcemap: Option<&wesl::sourcemap::BasicSourceMap>,
) -> Vec<String> {
    let mut tokens = Vec::new();
    let bytes = line.as_bytes();
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i].is_ascii_alphabetic() || bytes[i] == b'_' {
            let start = i;
            while i < bytes.len() && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                i += 1;
            }
            if let Ok(tok) = std::str::from_utf8(&bytes[start..i]) {
                let mapped = sourcemap
                    .and_then(|sm| sm.item(tok))
                    .map(|entry| entry.name.as_str())
                    .unwrap_or(tok);
                if !matches!(mapped, "let" | "var" | "const" | "return" | "fn" | "if" | "else") {
                    tokens.push(mapped.to_string());
                }
            }
        } else {
            i += 1;
        }
    }
    tokens
}

fn find_decl_line_in_wesl(orig_src: &str, decl_name: &str) -> Option<(usize, usize)> {
    let lines: Vec<&str> = orig_src.split('\n').collect();
    for (idx, line) in lines.iter().enumerate() {
        let trimmed = line.trim_start();
        if let Some(found) = extract_decl_ident_from_line(trimmed)
            && found == decl_name
        {
            // Find end of this declaration block
            let mut depth = 0i32;
            let mut saw_open = false;
            let mut end_idx = idx;
            for (j, l2) in lines.iter().enumerate().skip(idx) {
                for b in l2.bytes() {
                    if b == b'{' {
                        depth += 1;
                        saw_open = true;
                    } else if b == b'}' {
                        depth -= 1;
                    }
                }
                end_idx = j;
                if (saw_open && depth <= 0) || (!saw_open && l2.contains(';')) {
                    break;
                }
            }
            return Some((idx + 1, end_idx + 1));
        }
    }
    None
}

fn map_wgsl_location_to_wesl(
    wgsl_source: &str,
    loc: Option<naga::SourceLocation>,
    sourcemap: Option<&wesl::sourcemap::BasicSourceMap>,
    default_file: &str,
    default_source: &str,
) -> (String, usize, usize) {
    let Some(loc) = loc else {
        return (default_file.to_string(), 1, 1);
    };
    let offset = (loc.offset as usize).min(wgsl_source.len());
    let decls = scan_wgsl_top_decls(wgsl_source);
    let enclosing = decls
        .iter()
        .find(|d| offset >= d.start_byte && offset <= d.end_byte);

    let (orig_file, orig_src, orig_decl_name, wgsl_decl_start_line) = if let Some(d) = enclosing {
        if let Some(sm) = sourcemap
            && let Some(entry) = sm.item(&d.ident)
        {
            let file = sm
                .display_name(&entry.path)
                .unwrap_or(default_file)
                .to_string();
            let src = sm.source(&entry.path).unwrap_or(default_source);
            (file, src, entry.name.clone(), d.start_line)
        } else {
            (
                default_file.to_string(),
                default_source,
                d.ident.clone(),
                d.start_line,
            )
        }
    } else {
        return (
            default_file.to_string(),
            loc.line_number as usize,
            loc.line_position as usize,
        );
    };

    let wgsl_lines: Vec<&str> = wgsl_source.split('\n').collect();
    let wgsl_err_line = wgsl_lines
        .get((loc.line_number as usize).saturating_sub(1))
        .copied()
        .unwrap_or("");
    let target_tokens = unmangle_identifiers_in_line(wgsl_err_line, sourcemap);

    if let Some((decl_start, decl_end)) = find_decl_line_in_wesl(orig_src, &orig_decl_name) {
        let orig_lines: Vec<&str> = orig_src.split('\n').collect();
        if !target_tokens.is_empty() {
            let mut best_line = None;
            let mut best_score = 0usize;
            for line_no in decl_start..=decl_end.min(orig_lines.len()) {
                let cand = orig_lines[line_no - 1];
                let cand_trimmed = cand.trim_start();
                if cand_trimmed.starts_with("//") {
                    continue;
                }
                let score = target_tokens
                    .iter()
                    .filter(|tok| cand.contains(tok.as_str()))
                    .count();
                if score > best_score {
                    best_score = score;
                    best_line = Some(line_no);
                }
            }
            if let Some(hit_line) = best_line
                && best_score > 0
            {
                let col = orig_lines[hit_line - 1]
                    .find(|c: char| !c.is_ascii_whitespace())
                    .map(|i| i + 1)
                    .unwrap_or(1);
                return (orig_file, hit_line, col);
            }
        }
        let rel_offset = (loc.line_number as usize).saturating_sub(wgsl_decl_start_line);
        let mapped_line = (decl_start + rel_offset).min(decl_end);
        return (orig_file, mapped_line, 1);
    }

    (orig_file, 1, 1)
}

// ---------------------------------------------------------------------------
// Default Bevy 0.20 pipeline constants & specialization helpers
// ---------------------------------------------------------------------------

fn default_bevy_020_constants() -> BTreeMap<String, String> {
    let mut c = BTreeMap::new();
    c.insert("MATERIAL_BIND_GROUP".to_string(), "3".to_string());
    c.insert("MAX_DIRECTIONAL_LIGHTS".to_string(), "10".to_string());
    c.insert("MAX_CASCADES_PER_LIGHT".to_string(), "4".to_string());
    c.insert("MAX_RECT_LIGHTS".to_string(), "8".to_string());
    c.insert("PER_OBJECT_BUFFER_BATCH_SIZE".to_string(), "128".to_string());
    c.insert(
        "TONEMAPPING_LUT_TEXTURE_BINDING_INDEX".to_string(),
        "18".to_string(),
    );
    c.insert(
        "TONEMAPPING_LUT_SAMPLER_BINDING_INDEX".to_string(),
        "19".to_string(),
    );
    c.insert(
        "SCREEN_SPACE_SPECULAR_TRANSMISSION_BLUR_TAPS".to_string(),
        "8".to_string(),
    );
    c.insert("SHADOW_SAMPLES".to_string(), "6".to_string());
    c.insert("SORTED_FRAGMENT_MAX_COUNT".to_string(), "64".to_string());
    c.insert("SLICE_COUNT".to_string(), "3".to_string());
    c.insert("SAMPLES_PER_SLICE_SIDE".to_string(), "3".to_string());
    c
}

fn is_numeric_wgsl_literal(s: &str) -> bool {
    let trimmed = s.trim();
    if trimmed.is_empty() {
        return false;
    }
    let body = trimmed.strip_prefix('-').unwrap_or(trimmed);
    let body = body
        .strip_suffix('u')
        .or_else(|| body.strip_suffix('i'))
        .or_else(|| body.strip_suffix('f'))
        .unwrap_or(body);
    if let Some(hex) = body.strip_prefix("0x").or_else(|| body.strip_prefix("0X")) {
        !hex.is_empty() && hex.chars().all(|c| c.is_ascii_hexdigit())
    } else {
        body.parse::<f64>().is_ok()
    }
}

fn make_diagnostic_obj(
    file: &str,
    line: usize,
    column: usize,
    kind: &str,
    spec: Option<&BTreeMap<String, JsonVal>>,
    message: String,
) -> JsonVal {
    let mut obj = BTreeMap::new();
    obj.insert("file".to_string(), JsonVal::Str(file.to_string()));
    obj.insert("line".to_string(), JsonVal::Int(line as i64));
    obj.insert("column".to_string(), JsonVal::Int(column as i64));
    obj.insert("kind".to_string(), JsonVal::Str(kind.to_string()));
    if let Some(sp) = spec {
        obj.insert("specialization".to_string(), JsonVal::Obj(sp.clone()));
    }
    obj.insert("message".to_string(), JsonVal::Str(message));
    JsonVal::Obj(obj)
}

// ---------------------------------------------------------------------------
// Main validation driver
// ---------------------------------------------------------------------------

fn parse_custom_import_module_path(spec: &str) -> Option<ModulePath> {
    let norm = spec.replace('/', "::");
    let mut segs = norm.split("::").filter(|s| !s.is_empty());
    let pkg = segs.next()?.to_string();
    let comps: Vec<String> = segs.map(str::to_string).collect();
    Some(ModulePath::new(PathOrigin::Package(pkg), comps))
}

fn run_validation(req: &JsonVal) -> Result<(bool, JsonVal), String> {
    let root = req
        .as_obj()
        .ok_or_else(|| "request root must be a JSON object".to_string())?;
    let package_name = root
        .get("package_name")
        .and_then(JsonVal::as_str)
        .unwrap_or("cinderloom")
        .to_string();

    let upstream_arr = root
        .get("upstream_modules")
        .and_then(JsonVal::as_arr)
        .ok_or_else(|| "missing upstream_modules array".to_string())?;

    let mut upstream_by_path: HashMap<ModulePath, UpstreamEntry> = HashMap::new();
    for item in upstream_arr {
        let obj = item
            .as_obj()
            .ok_or_else(|| "upstream_modules entry must be object".to_string())?;
        let pkg = obj
            .get("package")
            .and_then(JsonVal::as_str)
            .ok_or_else(|| "upstream module missing package".to_string())?;
        let comps: Vec<String> = obj
            .get("components")
            .and_then(JsonVal::as_arr)
            .ok_or_else(|| "upstream module missing components".to_string())?
            .iter()
            .filter_map(JsonVal::as_str)
            .map(str::to_string)
            .collect();
        let fs_path = PathBuf::from(
            obj.get("fs_path")
                .and_then(JsonVal::as_str)
                .ok_or_else(|| "upstream module missing fs_path".to_string())?,
        );
        let display_name = obj
            .get("display_name")
            .and_then(JsonVal::as_str)
            .unwrap_or("")
            .to_string();

        let entry = UpstreamEntry {
            fs_path: fs_path.clone(),
            display_name,
        };
        let mp = ModulePath::new(PathOrigin::Package(pkg.to_string()), comps);
        upstream_by_path.insert(mp, entry.clone());

        // Also register `#define_import_path <mod::path>` if present in `.wgsl`
        if fs_path.extension().and_then(|e| e.to_str()) == Some("wgsl")
            && let Ok(head) = fs::read_to_string(&fs_path)
            && head.contains("#define_import_path")
            && let Ok((_, Some(custom))) = preprocess_shader_source(&head, true)
            && let Some(custom_mp) = parse_custom_import_module_path(&custom)
        {
            upstream_by_path.entry(custom_mp).or_insert(entry);
        }
    }

    let local_arr = root
        .get("local_modules")
        .and_then(JsonVal::as_arr)
        .ok_or_else(|| "missing local_modules array".to_string())?;

    let mut locals: Vec<LocalShader> = Vec::with_capacity(local_arr.len());
    let mut local_by_path: HashMap<ModulePath, usize> = HashMap::new();
    let mut rel_to_idx: HashMap<String, usize> = HashMap::new();
    let mut diagnostics: Vec<JsonVal> = Vec::new();

    for item in local_arr {
        let obj = item
            .as_obj()
            .ok_or_else(|| "local_modules entry must be object".to_string())?;
        let rel = obj
            .get("rel")
            .and_then(JsonVal::as_str)
            .ok_or_else(|| "local module missing rel".to_string())?
            .to_string();
        let repo_rel = obj
            .get("repo_rel")
            .and_then(JsonVal::as_str)
            .unwrap_or(&rel)
            .to_string();
        let comps: Vec<String> = obj
            .get("components")
            .and_then(JsonVal::as_arr)
            .ok_or_else(|| "local module missing components".to_string())?
            .iter()
            .filter_map(JsonVal::as_str)
            .map(str::to_string)
            .collect();
        let fs_path = PathBuf::from(
            obj.get("fs_path")
                .and_then(JsonVal::as_str)
                .ok_or_else(|| "local module missing fs_path".to_string())?,
        );
        let is_explicit_library = obj
            .get("is_explicit_library")
            .and_then(JsonVal::as_bool)
            .unwrap_or(false);
        let explicit_entry_points = obj
            .get("explicit_entry_points")
            .and_then(JsonVal::as_arr)
            .map(|arr| {
                arr.iter()
                    .filter_map(JsonVal::as_str)
                    .map(str::to_string)
                    .collect::<Vec<_>>()
            });
        let specializations: Vec<BTreeMap<String, JsonVal>> = match obj
            .get("specializations")
            .and_then(JsonVal::as_arr)
        {
            Some(arr) if !arr.is_empty() => arr
                .iter()
                .filter_map(|v| v.as_obj().cloned())
                .collect(),
            _ => vec![BTreeMap::new()],
        };

        let raw_source = fs::read_to_string(&fs_path)
            .map_err(|e| format!("failed reading {}: {e}", repo_rel))?;

        let (cleaned_source, tu_opt) = match preprocess_shader_source(&raw_source, false) {
            Ok((cleaned, _)) => match cleaned.parse::<TranslationUnit>() {
                Ok(tu) => (cleaned, Some(tu)),
                Err(parse_err) => {
                    let (line, col) = byte_offset_to_line_col(&cleaned, parse_err.span.range().start);
                    let mp = ModulePath::new(PathOrigin::Package(package_name.clone()), comps.clone());
                    let rendered = wesl::error::Diagnostic::from(parse_err)
                        .with_source(cleaned.clone())
                        .with_module_path(mp, Some(repo_rel.clone()))
                        .render_plain();
                    diagnostics.push(make_diagnostic_obj(
                        &repo_rel,
                        line,
                        col,
                        "wesl_parse_error",
                        None,
                        format!("{repo_rel}:{line}:{col}: {rendered}"),
                    ));
                    (cleaned, None)
                }
            },
            Err(hit) => {
                diagnostics.push(make_diagnostic_obj(
                    &repo_rel,
                    hit.line,
                    hit.column,
                    "untranslated_naga_oil_directive",
                    None,
                    format!(
                        "{repo_rel}:{}:{}: untranslated naga_oil preprocessor directive `{}`; use WESL `@if(...)` conditional translation instead",
                        hit.line, hit.column, hit.directive
                    ),
                ));
                (raw_source, None)
            }
        };

        let idx = locals.len();
        rel_to_idx.insert(rel.clone(), idx);
        local_by_path.insert(
            ModulePath::new(PathOrigin::Package(package_name.clone()), comps.clone()),
            idx,
        );
        local_by_path.insert(ModulePath::new(PathOrigin::Absolute, comps.clone()), idx);

        locals.push(LocalShader {
            rel,
            repo_rel,
            components: comps,
            source: cleaned_source,
            tu: tu_opt,
            explicit_entry_points,
            is_explicit_library,
            specializations,
        });
    }

    if !diagnostics.is_empty() {
        let mut resp = BTreeMap::new();
        resp.insert("ok".to_string(), JsonVal::Bool(false));
        resp.insert("error".to_string(), JsonVal::Str("validation_failed".to_string()));
        resp.insert("diagnostics".to_string(), JsonVal::Arr(diagnostics));
        return Ok((false, JsonVal::Obj(resp)));
    }

    // Build local reverse-dependency graph (`lib_idx -> set of consumer_idxs`)
    let mut rev_deps: Vec<BTreeSet<usize>> = vec![BTreeSet::new(); locals.len()];
    let mut is_library: Vec<bool> = vec![false; locals.len()];
    for (idx, shader) in locals.iter().enumerate() {
        if let Some(tu) = &shader.tu {
            let self_mp = ModulePath::new(
                PathOrigin::Package(package_name.clone()),
                shader.components.clone(),
            );
            let deps = scan_local_dependencies(
                tu,
                &shader.source,
                &self_mp,
                &package_name,
                &local_by_path,
                idx,
            );
            for dep_idx in deps {
                rev_deps[dep_idx].insert(idx);
            }
            let mut ast_eps = Vec::new();
            collect_tu_entry_points(&tu.global_declarations, &mut ast_eps);
            is_library[idx] = if shader.is_explicit_library {
                true
            } else if let Some(exp) = &shader.explicit_entry_points {
                exp.is_empty()
            } else {
                ast_eps.is_empty()
            };
        }
    }

    // Determine target set: all locals by default, or selected_rels + transitive reverse dependents
    let target_indices: BTreeSet<usize> = match root.get("selected_rels").and_then(JsonVal::as_arr) {
        Some(sel) => {
            let mut visited = BTreeSet::new();
            let mut stack = Vec::new();
            for v in sel {
                if let Some(r) = v.as_str()
                    && let Some(&idx) = rel_to_idx.get(r)
                    && visited.insert(idx)
                {
                    stack.push(idx);
                }
            }
            while let Some(cur) = stack.pop() {
                for &consumer_idx in &rev_deps[cur] {
                    if visited.insert(consumer_idx) {
                        stack.push(consumer_idx);
                    }
                }
            }
            visited
        }
        None => (0..locals.len()).collect(),
    };

    let mut validated_shaders = 0i64;
    let mut library_shaders = 0i64;
    let mut validated_variants = 0i64;
    let mut covered_locals: BTreeSet<usize> = BTreeSet::new();

    // Order non-library root shaders first so `covered_locals` records which library modules
    // were genuinely compiled and validated by Naga; any uncovered library (including cyclic
    // library-only clusters or conditionally bypassed libraries) is then compiled directly.
    let mut ordered_indices: Vec<usize> = Vec::with_capacity(target_indices.len());
    for &idx in &target_indices {
        if !is_library[idx] {
            ordered_indices.push(idx);
        }
    }
    for &idx in &target_indices {
        if is_library[idx] {
            ordered_indices.push(idx);
        }
    }

    for idx in ordered_indices {
        let shader = &locals[idx];
        let lib_only = is_library[idx];
        if lib_only {
            library_shaders += 1;
            if covered_locals.contains(&idx) {
                continue;
            }
        } else {
            validated_shaders += 1;
        }

        let main_mp = ModulePath::new(
            PathOrigin::Package(package_name.clone()),
            shader.components.clone(),
        );

        for spec_map in &shader.specializations {
            validated_variants += 1;
            let mut options = wesl::CompileOptions {
                imports: true,
                condcomp: true,
                visibility: false,
                sourcemap: true,
                keep_main: lib_only,
                ..Default::default()
            };
            let mut constants = default_bevy_020_constants();
            for (k, v) in spec_map {
                match v {
                    JsonVal::Bool(b) => {
                        options.features.flags.insert(k.clone(), (*b).into());
                    }
                    JsonVal::Int(n) => {
                        options.features.flags.insert(k.clone(), true.into());
                        constants.insert(k.clone(), n.to_string());
                    }
                    JsonVal::Str(s) => {
                        if s == "true" || s == "false" {
                            options
                                .features
                                .flags
                                .insert(k.clone(), (s == "true").into());
                        } else if is_numeric_wgsl_literal(s) {
                            options.features.flags.insert(k.clone(), true.into());
                            constants.insert(k.clone(), s.clone());
                        } else {
                            options.features.flags.insert(k.clone(), true.into());
                            options.features.flags.insert(s.clone(), true.into());
                        }
                    }
                    _ => {}
                }
            }

            let constants_source: String = constants
                .iter()
                .map(|(name, val)| format!("const {name} = {val};\n"))
                .collect();

            let resolver = BevyWeslResolver {
                local_by_path: &local_by_path,
                locals: &locals,
                upstream_by_path: &upstream_by_path,
                upstream_cache: RefCell::new(HashMap::new()),
                directive_error: RefCell::new(None),
                constants_source: &constants_source,
            };

            if let Some(tu) = &shader.tu
                && let Err((line, col, msg)) = verify_active_imports(
                    tu,
                    &shader.source,
                    &main_mp,
                    &shader.repo_rel,
                    &options.features,
                    &resolver,
                )
            {
                if let Some((up_file, hit)) = resolver.directive_error.borrow().clone() {
                    diagnostics.push(make_diagnostic_obj(
                        &up_file,
                        hit.line,
                        hit.column,
                        "untranslated_naga_oil_directive",
                        Some(spec_map),
                        format!(
                            "{up_file}:{}:{}: untranslated naga_oil preprocessor directive `{}`",
                            hit.line, hit.column, hit.directive
                        ),
                    ));
                } else {
                    diagnostics.push(make_diagnostic_obj(
                        &shader.repo_rel,
                        line,
                        col,
                        "wesl_import_error",
                        Some(spec_map),
                        msg,
                    ));
                }
                continue;
            }

            let compiled = match wesl::compile(&main_mp, &options, &resolver) {
                Ok(c) => c,
                Err(err) => {
                    if let Some((up_file, hit)) = resolver.directive_error.borrow().clone() {
                        diagnostics.push(make_diagnostic_obj(
                            &up_file,
                            hit.line,
                            hit.column,
                            "untranslated_naga_oil_directive",
                            Some(spec_map),
                            format!(
                                "{up_file}:{}:{}: untranslated naga_oil preprocessor directive `{}`",
                                hit.line, hit.column, hit.directive
                            ),
                        ));
                    } else {
                        let diag = err.diagnostic();
                        let file = diag
                            .detail
                            .display_name
                            .clone()
                            .unwrap_or_else(|| shader.repo_rel.clone());
                        let (line, col) = match (&diag.detail.source, &diag.detail.span) {
                            (Some(src), Some(sp)) => byte_offset_to_line_col(src, sp.range().start),
                            _ => (1, 1),
                        };
                        let plain = diag.render_plain();
                        diagnostics.push(make_diagnostic_obj(
                            &file,
                            line,
                            col,
                            "wesl_compile_error",
                            Some(spec_map),
                            format!("{file}:{line}:{col}: {plain}"),
                        ));
                    }
                    continue;
                }
            };

            let mut dep_import_failed = false;
            for used_mod in &compiled.modules {
                let used_canon = BevyWeslResolver::canonicalize_pkg_origin(&used_mod.path);
                if let Some(&dep_idx) = local_by_path.get(&used_canon)
                    && dep_idx != idx
                    && let Some(dep_tu) = &locals[dep_idx].tu
                    && let Err((line, col, msg)) = verify_active_imports(
                        dep_tu,
                        &locals[dep_idx].source,
                        &used_canon,
                        &locals[dep_idx].repo_rel,
                        &options.features,
                        &resolver,
                    )
                {
                    diagnostics.push(make_diagnostic_obj(
                        &locals[dep_idx].repo_rel,
                        line,
                        col,
                        "wesl_import_error",
                        Some(spec_map),
                        msg,
                    ));
                    dep_import_failed = true;
                    break;
                }
            }
            if dep_import_failed {
                continue;
            }

            let wgsl_source = compiled.to_string();

            let naga_module = match naga::front::wgsl::parse_str(&wgsl_source) {
                Ok(m) => m,
                Err(parse_err) => {
                    let (orig_file, orig_line, orig_col) = map_wgsl_location_to_wesl(
                        &wgsl_source,
                        parse_err.location(&wgsl_source),
                        compiled.sourcemap.as_ref(),
                        &shader.repo_rel,
                        &shader.source,
                    );
                    let emitted = parse_err.emit_to_string_with_path(&wgsl_source, &orig_file);
                    diagnostics.push(make_diagnostic_obj(
                        &orig_file,
                        orig_line,
                        orig_col,
                        "naga_parse_error",
                        Some(spec_map),
                        format!("{orig_file}:{orig_line}:{orig_col}: {}\n{emitted}", parse_err.message()),
                    ));
                    continue;
                }
            };

            let mut validator = naga::valid::Validator::new(
                naga::valid::ValidationFlags::all(),
                naga::valid::Capabilities::all(),
            );
            validator
                .subgroup_stages(naga::valid::ShaderStages::all())
                .subgroup_operations(naga::valid::SubgroupOperationSet::all());

            if let Err(valid_err) = validator.validate(&naga_module) {
                let deepest_loc = valid_err
                    .spans()
                    .last()
                    .map(|(sp, _)| sp.location(&wgsl_source))
                    .or_else(|| valid_err.location(&wgsl_source));
                let (orig_file, orig_line, orig_col) = map_wgsl_location_to_wesl(
                    &wgsl_source,
                    deepest_loc,
                    compiled.sourcemap.as_ref(),
                    &shader.repo_rel,
                    &shader.source,
                );
                let emitted = valid_err.emit_to_string_with_path(&wgsl_source, &orig_file);
                diagnostics.push(make_diagnostic_obj(
                    &orig_file,
                    orig_line,
                    orig_col,
                    "naga_validation_error",
                    Some(spec_map),
                    format!("{orig_file}:{orig_line}:{orig_col}: {valid_err}\n{emitted}"),
                ));
                continue;
            }

            for used_mod in &compiled.modules {
                let used_canon = BevyWeslResolver::canonicalize_pkg_origin(&used_mod.path);
                if let Some(&dep_idx) = local_by_path.get(&used_canon) {
                    covered_locals.insert(dep_idx);
                }
            }
            covered_locals.insert(idx);

            if let Some(expected_eps) = &shader.explicit_entry_points {
                for exp_ep in expected_eps {
                    let exists = naga_module.entry_points.iter().any(|ep| ep.name == *exp_ep);
                    if !exists {
                        let found: Vec<&str> = naga_module
                            .entry_points
                            .iter()
                            .map(|ep| ep.name.as_str())
                            .collect();
                        diagnostics.push(make_diagnostic_obj(
                            &shader.repo_rel,
                            1,
                            1,
                            "missing_entry_point",
                            Some(spec_map),
                            format!(
                                "{}:1:1: missing expected entry point `{exp_ep}` (found: [{}])",
                                shader.repo_rel,
                                found.join(", ")
                            ),
                        ));
                    }
                }
            }
        }
    }

    let ok = diagnostics.is_empty();
    let mut resp = BTreeMap::new();
    resp.insert("ok".to_string(), JsonVal::Bool(ok));
    if !ok {
        resp.insert(
            "error".to_string(),
            JsonVal::Str("validation_failed".to_string()),
        );
        resp.insert("diagnostics".to_string(), JsonVal::Arr(diagnostics));
    } else {
        resp.insert(
            "validated_shaders".to_string(),
            JsonVal::Int(validated_shaders),
        );
        resp.insert("library_shaders".to_string(), JsonVal::Int(library_shaders));
        resp.insert(
            "validated_variants".to_string(),
            JsonVal::Int(validated_variants),
        );
    }
    Ok((ok, JsonVal::Obj(resp)))
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.iter().any(|a| a == "--version-info") {
        let mut info = BTreeMap::new();
        info.insert(
            "wesl".to_string(),
            JsonVal::Str(VALIDATOR_WESL_VERSION.to_string()),
        );
        info.insert(
            "naga".to_string(),
            JsonVal::Str(VALIDATOR_NAGA_VERSION.to_string()),
        );
        let mut out = String::new();
        write_json(&JsonVal::Obj(info), &mut out);
        println!("{out}");
        return;
    }

    let mut input = String::new();
    if let Err(e) = io::stdin().read_to_string(&mut input) {
        eprintln!("wb-wesl-check validator failed reading stdin: {e}");
        std::process::exit(2);
    }

    let mut parser = JsonParser::new(&input);
    let req = match parser.parse_all() {
        Ok(v) => v,
        Err(e) => {
            eprintln!("wb-wesl-check validator received invalid JSON request: {e}");
            std::process::exit(2);
        }
    };

    match run_validation(&req) {
        Ok((ok, resp)) => {
            let mut out = String::new();
            write_json(&resp, &mut out);
            println!("{out}");
            if !ok {
                std::process::exit(1);
            }
        }
        Err(e) => {
            let mut resp = BTreeMap::new();
            resp.insert("ok".to_string(), JsonVal::Bool(false));
            resp.insert("error".to_string(), JsonVal::Str("internal_error".to_string()));
            resp.insert("message".to_string(), JsonVal::Str(e));
            let mut out = String::new();
            write_json(&JsonVal::Obj(resp), &mut out);
            println!("{out}");
            std::process::exit(1);
        }
    }
}
