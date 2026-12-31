"""Inspect binary glTF exports and synchronize the manifests that reference them."""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from graphlib import TopologicalSorter
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import tomllib

import wbconf
import wbverify

STREAMS = {"POSITION", "NORMAL", "TEXCOORD_0", "TANGENT", "COLOR_0"}
COMPONENTS = {5120: "b", 5121: "B", 5122: "h", 5123: "H", 5125: "I", 5126: "f"}
WIDTH = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}
IDENTITY = (1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _integer(value, minimum=0):
    _require(type(value) is int and value >= minimum, f"invalid integer {value!r}")
    return value


def _json(data):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            _require(key not in obj, f"duplicate JSON key {key!r}")
            obj[key] = value
        return obj

    def finite(value):
        number = float(value)
        _require(math.isfinite(number), f"nonfinite JSON value {value}")
        return number

    doc = json.loads(data.decode("utf-8"), object_pairs_hook=unique,
                     parse_float=finite, parse_constant=finite)
    _require(isinstance(doc, dict), "expected a JSON object")
    return doc


def glb_chunks(data, *, reject_preview=True):
    """Return decoded JSON and a zero-copy BIN view. Khronos also accepts JSON-only files."""
    _require(len(data) >= 20, "truncated GLB header")
    magic, version, size, length, kind = struct.unpack_from("<4sIII4s", data)
    end = 20 + length
    _require((magic, version, kind) == (b"glTF", 2, b"JSON") and size == len(data)
             and end <= size and 0 < length <= wbverify.MAX_GLB_JSON_CHUNK_BYTES,
             "invalid GLB header or truncated JSON chunk")
    doc = _json(data[20:end])
    for key in ("buffers", "images"):
        for resource in doc.get(key, []):
            _require(resource.get("uri", "data:").startswith("data:"), "external resource URI")
    for obj in (doc, doc.get("asset", {})):
        extras = obj.get("extras", {})
        _require(isinstance(extras, dict), "GLB extras must be an object")
        if reject_preview:
            _require(obj.get("wb_fast_dev_preview") is not True
                     and extras.get("wb_fast_dev_preview") is not True, "wb_fast_dev_preview=true")
    _require(length % 4 == 0, "unaligned GLB JSON chunk")
    if end == size:
        return doc, None
    _require(end + 8 <= size, "truncated GLB BIN header")
    length, kind = struct.unpack_from("<I4s", data, end)
    _require(kind == b"BIN\0" and length % 4 == 0 and end + 8 + length == size,
             "invalid or truncated GLB BIN chunk")
    return doc, memoryview(data)[end+8:]


def _transform(node):
    def vector(key, default):
        values = node.get(key, default)
        _require(len(values) == len(default) and all(type(v) in (float, int) and math.isfinite(v)
                                                     for v in values), f"invalid node {key}")
        return tuple(values)

    if "matrix" in node:
        _require(not {"scale", "rotation", "translation"}.intersection(node), "mixed matrix and TRS")
        return vector("matrix", IDENTITY)
    tx, ty, tz = vector("translation", (0, 0, 0))
    sx, sy, sz = vector("scale", (1, 1, 1))
    x, y, z, w = vector("rotation", (0, 0, 0, 1))
    _require(abs(x*x+y*y+z*z+w*w-1) < 1e-4, "invalid node rotation quaternion")
    # Column-major T * R * S, as encoded by glTF.
    return ((1-2*(y*y+z*z))*sx, 2*(x*y+z*w)*sx, 2*(x*z-y*w)*sx, 0,
            2*(x*y-z*w)*sy, (1-2*(x*x+z*z))*sy, 2*(y*z+x*w)*sy, 0,
            2*(x*z+y*w)*sz, 2*(y*z-x*w)*sz, (1-2*(x*x+y*y))*sz, 0,
            tx, ty, tz, 1)


def _mesh_nodes(doc, counts):
    nodes = doc["nodes"]
    children = set()
    for node in nodes:
        for i in node.get("children", []):
            _require(_integer(i) < len(nodes) and i not in children, "invalid child or multiple parents")
            children.add(i)
    stack = [(i, IDENTITY) for i in range(len(nodes)) if i not in children]
    visited = 0
    triangles, matrices = {}, {}
    while stack:
        i, parent = stack.pop()
        visited += 1
        node = nodes[i]
        local = _transform(node)
        world = tuple(sum(parent[row+4*k]*local[4*col+k] for k in range(4))
                      for col in range(4) for row in range(4))
        _require(all(map(math.isfinite, world)), "nonfinite world transform")
        stack.extend((j, world) for j in node.get("children", []))
        if "mesh" in node:
            name = node.get("name", f"node_{i}")
            _require(isinstance(name, str) and name not in triangles, f"duplicate or invalid mesh node {name}")
            triangles[name] = counts[_integer(node["mesh"])]
            matrices[name] = world
    _require(visited == len(nodes), "node hierarchy cycle")
    _require(triangles, "no mesh nodes")
    return triangles, matrices


@dataclass
class Accessor:
    count: int
    component: int
    shape: str
    normalized: bool
    layout: struct.Struct
    stride: int
    data: memoryview

    def values(self):
        if self.stride == self.layout.size:
            return self.layout.iter_unpack(self.data)
        return (self.layout.unpack_from(self.data, i*self.stride) for i in range(self.count))


def _accessors(doc, binary):
    _require(len(doc["buffers"]) == 1 and "uri" not in doc["buffers"][0], "expected one BIN buffer")
    size = _integer(doc["buffers"][0]["byteLength"], 1)
    _require(0 <= len(binary)-size <= 3, "GLB buffer size mismatch")
    views = []
    for view in doc["bufferViews"]:
        start = _integer(view.get("byteOffset", 0))
        end = start + _integer(view["byteLength"], 1)
        _require(_integer(view["buffer"]) == 0 and end <= size, "invalid bufferView extent")
        if "byteStride" in view:
            stride = _integer(view["byteStride"], 4)
            _require(stride <= 252 and stride % 4 == 0, "invalid byteStride")
        views.append((start, end, view.get("byteStride")))
    for acc in doc["accessors"]:
        _require("sparse" not in acc, "sparse accessors unsupported")
        start, end, stride = views[_integer(acc["bufferView"])]
        start += _integer(acc.get("byteOffset", 0))
        count = _integer(acc["count"], 1)
        component, shape = acc["componentType"], acc["type"]
        fmt = COMPONENTS[component]
        layout = struct.Struct("<"+fmt*WIDTH[shape])
        stride = stride or layout.size
        limit = start + (count-1)*stride + layout.size
        _require(start % struct.calcsize(fmt) == 0 and stride >= layout.size and limit <= end,
                 "invalid GLB accessor alignment or extent")
        yield Accessor(count, component, shape, acc.get("normalized", False),
                       layout, stride, binary[start:limit])


@dataclass
class GLBInfo:
    triangles: int
    node_triangles: dict[str, int]
    cavity_range: tuple[float, float] | None
    world_matrices: dict[str, tuple]


def check_budget(triangles, maximum):
    if maximum is not None:
        _require(triangles <= _integer(maximum), f"triangle budget exceeded ({triangles} > {maximum})")


def inspect_meshes(doc, binary, require_trim_streams=False, max_triangles=None):
    _require(binary is not None, "missing GLB BIN chunk")
    _require(doc["asset"]["version"] == "2.0", "expected glTF 2.0")
    accessors = list(_accessors(doc, binary))
    counts = []
    low, high = math.inf, -math.inf
    seen_colors = set()
    for mesh in doc["meshes"]:
        total = 0
        for prim in mesh["primitives"]:
            _require(_integer(prim.get("mode", 4)) == 4, "expected TRIANGLES primitive")
            attrs = prim["attributes"]
            required = STREAMS if require_trim_streams else {"POSITION"}
            _require(required <= attrs.keys(), f"missing {sorted(required - attrs.keys())}")
            streams = {key: accessors[_integer(i)] for key, i in attrs.items()}
            position = streams["POSITION"]
            _require(position.shape == "VEC3" and position.component == 5126, "invalid POSITION")
            for key, stream in streams.items():
                _require(stream.count == position.count, f"{key} vertex count mismatch")
            for key, shape in (("TEXCOORD_0", "VEC2"), ("NORMAL", "VEC3"), ("TANGENT", "VEC4")):
                if key in streams:
                    _require(streams[key].shape == shape, f"invalid {key} shape")
            if "COLOR_0" in attrs and attrs["COLOR_0"] not in seen_colors:
                seen_colors.add(attrs["COLOR_0"])
                color = streams["COLOR_0"]
                _require(color.shape in ("VEC3", "VEC4") and
                         ((color.component == 5126 and color.normalized is False) or
                          (color.component in (5121, 5123) and color.normalized is True)),
                         "invalid COLOR_0 component type or normalization")
                divisor = {5121: 255, 5123: 65535, 5126: 1}[color.component]
                for values in color.values():
                    if not all(map(math.isfinite, values)):
                        raise ValueError("nonfinite COLOR_0")
                    red = values[0]/divisor
                    if red < low:
                        low = red
                    if red > high:
                        high = red
            count = position.count
            if "indices" in prim:
                indices = accessors[_integer(prim["indices"])]
                _require(indices.shape == "SCALAR" and not indices.normalized
                         and indices.component in (5121, 5123, 5125), "invalid index accessor")
                _require(max(indices.values())[0] < count, "out-of-range vertex index")
                count = indices.count
            _require(count % 3 == 0, "incomplete TRIANGLES primitive")
            total += count // 3
        _require(total, "empty mesh")
        counts.append(total)
    nodes, matrices = _mesh_nodes(doc, counts)
    total = sum(nodes.values())
    check_budget(total, max_triangles)
    return GLBInfo(total, nodes, (low, high) if seen_colors else None, matrices)


def inspect_glb(data, require_trim_streams=False, max_triangles=None):
    try:
        return inspect_meshes(*glb_chunks(data), require_trim_streams, max_triangles)
    except (AttributeError, KeyError, TypeError, IndexError, OverflowError, struct.error) as exc:
        raise ValueError(f"invalid GLB structure: {exc}") from exc


def _git(root, *args, index=None):
    env = wbconf.scrub_git_context_env()
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    result = subprocess.run(["git", "--no-replace-objects", "-C", root, *args],
                            capture_output=True, env=env, timeout=60)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or f"git {args[0]} failed")
    return result.stdout


def _entries(root, staged=False, index=None):
    command = ("ls-files", "-s", "-z") if staged else ("ls-tree", "-rz", "HEAD")
    result = {}
    for item in _git(root, *command, index=index).split(b"\0"):
        if not item:
            continue
        meta, name = item.split(b"\t", 1)
        mode, second, third = meta.decode().split()
        if staged:
            _require(third == "0", f"unmerged git entry {name!r}")
        result[os.fsdecode(name)] = mode, second if staged else third
    return result


@contextmanager
def _batch(root):
    """Read one blob at a time from the chosen snapshot, including large pinned exports."""
    with subprocess.Popen(["git", "--no-replace-objects", "-C", root, "cat-file", "--batch"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          env=wbconf.scrub_git_context_env()) as proc:
        def read(entries, path):
            _require(path in entries, f"missing blob {path}")
            mode, oid = entries[path]
            _require(mode in ("100644", "100755"), f"{path}: expected regular git file")
            proc.stdin.write(oid.encode()+b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().split()
            _require(len(header) == 3 and header[:2] == [oid.encode(), b"blob"],
                     f"{path}: git cat-file failed")
            size = int(header[2])
            data = proc.stdout.read(size)
            _require(len(data) == size and proc.stdout.read(1) == b"\n", f"{path}: truncated git blob")
            return data

        try:
            yield read
        finally:
            proc.stdin.close()


def _disk(root, path):
    file = root/path
    _require(file.resolve() == file and file.is_file(), f"{path}: expected regular file, no symlinks")
    return file.read_bytes()


def _safe(raw):
    path = wbverify.normalize_manifest_relpath(raw)
    _require(path, f"unsafe asset path {raw!r}")
    return path


def _kind(path):
    return wbverify.is_manifest_filename(Path(path).name)


def _resolve(manifest, row, names):
    paths = {_safe(row[key]) for key in ("path", "file", "rel_path", "glb_file") if key in row}
    _require(len(paths) == 1, f"{manifest}: missing or conflicting asset paths")
    path = paths.pop()
    folder = Path(manifest).parent
    local = str(folder/path)
    if local in names or Path(manifest).name == "ARCHIVE_MANIFEST.json":
        return local
    # Match wbverify's repo-root and repeated directory-prefix conventions.
    if path.startswith(str(folder)+"/") and path in names:
        return path
    if folder.name and path.startswith(folder.name+"/"):
        return str(folder.parent/path)
    return local


@dataclass
class Reference:
    manifest: str
    row: dict
    producer: bool = False
    line: int | None = None


def _parse_manifest(path, data, names, references):
    text = data.decode("utf-8")
    if _kind(path) == "sha256sums":
        lines = text.splitlines(keepends=True)
        seen = set()
        for i, line in enumerate(lines):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            match = wbverify.SHA256_LINE_RX.fullmatch(line.rstrip("\r\n"))
            _require(match, f"{path}:{i+1}: malformed SHA256SUMS line")
            asset = str(Path(path).parent/_safe(match[2]))
            _require(asset not in seen, f"{path}: duplicate pin {asset}")
            seen.add(asset)
            references[asset].append(Reference(path, {"sha256": match[1]}, line=i))
        return lines

    doc = _json(data)
    if Path(path).name == "ARCHIVE_MANIFEST.json":
        _, _, errors = wbverify.parse_archive_manifest_strict(text, path)
        _require(not errors, "\n".join(errors))
        sections = ["assets"]
    else:
        sections = [key for key in ("files", "assets", "showcase_assets") if key in doc]
        _require(sections, f"{path}: missing files or assets")
    for section in sections:
        rows = doc[section]
        if section != "files" and isinstance(rows, dict):
            _require(all(key.strip() for key in rows), f"{path}: empty asset key")
            rows = list(rows.values())
        _require(isinstance(rows, list), f"{path}: invalid {section}")
        for row in rows:
            if isinstance(row, str):
                row = {"path": row}
            _require(isinstance(row, dict), f"{path}: malformed {section} entry")
            asset = _resolve(path, row, names)
            producer = section == "files" and asset.lower().endswith(".glb")
            references[asset].append(Reference(path, row, producer))
    return doc


def _geometry(row):
    # Preserve the consumer's spelling of the asset path. Include all producer
    # metadata, including future fields, in the conflict and supersession checks.
    return {k: v for k, v in row.items() if k not in ("path", "file", "rel_path", "glb_file")}


def _signature(row):
    return json.dumps(_geometry(row), sort_keys=True)


def _owner(path, producers, precedence):
    def rank(ref):
        return next((i for i, name in enumerate(precedence)
                     if name in (ref.manifest, Path(ref.manifest).name)), len(precedence))

    ranks = {}
    for ref in producers:
        key = rank(ref)
        if key in ranks:
            other = ranks[key]
            _require(other.manifest != ref.manifest, f"{path}: duplicate producer row")
            _require(_signature(other.row) == _signature(ref.row),
                     f"{path}: ambiguous precedence for {other.manifest} and {ref.manifest}")
        ranks[key] = ref
    return ranks[min(ranks)]


def _validate_geometry(path, row, info):
    for field in ("triangles", "triangle_count"):
        if field in row:
            _require(_integer(row[field]) == info.triangles,
                     f"{path}: {field} disagrees with {info.triangles} binary triangles")
    if "node_triangles" in row:
        counts = row["node_triangles"]
        _require(isinstance(counts, dict) and all(type(n) is int for n in counts.values())
                 and counts == info.node_triangles, f"{path}: node_triangles mismatch")
    if "nodes" in row:
        nodes = row["nodes"]
        _require(isinstance(nodes, (dict, list)), f"{path}: invalid nodes")
        names = [n["name"] if isinstance(n, dict) else n for n in nodes]
        _require(len(names) == len(set(names)) and set(names) == info.node_triangles.keys(),
                 f"{path}: mesh node names mismatch")
    for key in ("triangle_budget", "max_triangles"):
        if key in row:
            check_budget(info.triangles, row[key])


def _supersede(
    path,
    refs,
    docs,
    precedence,
    info,
    digest,
    allowed,
    changed,
    *,
    original=None,
    head_read=None,
    explicit_approved=None,
    reconcile_shared=False,
):
    producers = [ref for ref in refs if ref.producer]
    if not producers:
        return None
    owner = _owner(path, producers, precedence)
    row = owner.row
    _require(row.get("sha256", "").lower() == digest,
             f"{path}: stale producer sha256 in {owner.manifest}, re-run the authoritative Blender producer first")
    _require("triangles" in row and "node_triangles" in row, f"{path}: incomplete producer geometry")
    _validate_geometry(path, row, info)
    source = docs[owner.manifest]
    for ref in producers:
        if ref is owner:
            continue
        dest = docs[ref.manifest]
        for key in source.keys() & dest.keys():
            if "occupancy" in key or key in ("grid_spacing", "grid_version", "grid_size"):
                _require(source[key] == dest[key], f"{path}: incompatible occupancy metadata {key}")
        if _signature(ref.row) != _signature(row):
            _require(allowed, f"{ref.manifest}: stale shared record for {path}")
            if original is not None and head_read is not None:
                head_sub = head_read(ref.manifest)
                _require(
                    head_sub is not None and original.get(ref.manifest) == head_sub,
                    f"{ref.manifest}: unapproved pre-existing subordinate producer drift (sha256/HEAD)",
                )
            for key in _geometry(ref.row):
                del ref.row[key]
            ref.row.update(_geometry(row))
            changed.add(ref.manifest)
    return owner.manifest


def _serialize(path, doc):
    if isinstance(doc, list):
        return "".join(doc).encode()
    return (json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False)+"\n").encode()


def _add_pins(docs, refs, approved, changed):
    for path in sorted(approved - docs.keys()):
        candidates = [m for m in docs if Path(m).name == "SHA256SUMS.pinned"
                      and Path(path).is_relative_to(Path(m).parent)]
        if not candidates:
            continue
        target = max(candidates, key=len)
        if any(ref.manifest == target for ref in refs[path]):
            continue
        lines = docs[target]
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        rel = Path(_safe(path)).relative_to(Path(target).parent)
        refs[path].append(Reference(target, {"sha256": ""}, line=len(lines)))
        lines.append("0"*64+f"  {rel}\n")
        changed.add(target)


def _metadata(path, ref, digest, size, executable, allowed, docs, changed):
    row = ref.row
    if "executable" in row:
        _require(row["executable"] is executable, f"{path}: executable mode mismatch")
    for field, value in (("sha256", digest), ("bytes", size), ("glb_bytes", size)):
        if field not in row:
            continue
        old = row[field].lower() if field == "sha256" else _integer(row[field])
        if old == value:
            continue
        _require(allowed, f"{ref.manifest}: {path} {field} mismatch outside approved changes")
        row[field] = value
        if ref.line is not None:
            lines = docs[ref.manifest]
            lines[ref.line] = digest + lines[ref.line][64:]
        changed.add(ref.manifest)


def _is_head_producer_manifest(manifest, head_bytes, names):
    if not head_bytes or _kind(manifest) != "json" or Path(manifest).name == "ARCHIVE_MANIFEST.json":
        return False
    try:
        doc = _json(head_bytes)
    except ValueError:
        return False
    files = doc.get("files") if isinstance(doc, dict) else None
    if not isinstance(files, list):
        return False
    for row in files:
        r_dict = {"path": row} if isinstance(row, str) else row
        if not isinstance(r_dict, dict):
            continue
        try:
            if _resolve(manifest, r_dict, names).lower().endswith(".glb"):
                return True
        except ValueError:
            for k in ("path", "file", "rel_path", "glb_file"):
                v = r_dict.get(k)
                if isinstance(v, str) and v.lower().endswith(".glb"):
                    return True
    return False


def _verify_producer_only_approved_asset_changes(manifest, orig_bytes, head_read, owner_approved, names):
    head_bytes = head_read(manifest) if head_read is not None else None
    _require(head_bytes is not None and orig_bytes is not None and bool(owner_approved),
             f"{manifest}: unapproved pre-existing producer manifest drift")
    cur_doc = _json(orig_bytes)
    head_doc = _json(head_bytes)
    _require(isinstance(cur_doc, dict) and isinstance(head_doc, dict)
             and isinstance(cur_doc.get("files"), list)
             and isinstance(head_doc.get("files"), list),
             f"{manifest}: unapproved pre-existing producer manifest drift")
    lookup_names = set(names) | set(owner_approved)

    def _scrub(doc):
        out = {k: v for k, v in doc.items() if k != "files"}
        kept = []
        changed_approved = {}
        for row in doc["files"]:
            r_dict = {"path": row} if isinstance(row, str) else row
            _require(isinstance(r_dict, dict), f"{manifest}: unapproved pre-existing producer manifest drift")
            norm_p = _resolve(manifest, r_dict, lookup_names)
            if norm_p in owner_approved:
                _require(norm_p not in changed_approved, f"{manifest}: duplicate approved producer row {norm_p}")
                changed_approved[norm_p] = row
            else:
                kept.append(row)
        out["files"] = kept
        return out, changed_approved

    cur_rest, cur_app = _scrub(cur_doc)
    head_rest, head_app = _scrub(head_doc)
    _require(cur_rest == head_rest, f"{manifest}: unapproved pre-existing producer manifest drift")
    _require(set(head_app).issubset(set(cur_app)), f"{manifest}: unapproved producer row removal")
    saw_change = False
    for p in set(cur_app) | set(head_app):
        c_row = cur_app.get(p)
        h_row = head_app.get(p)
        if c_row != h_row:
            c_sha = (c_row.get("sha256") if isinstance(c_row, dict) else None) or ""
            h_sha = (h_row.get("sha256") if isinstance(h_row, dict) else None) or ""
            _require(
                bool(c_sha) and c_sha.lower() != h_sha.lower(),
                f"{manifest}: producer manifest edited without approved asset digest change for {p}",
            )
            saw_change = True
    _require(saw_change, f"{manifest}: producer manifest edited without approved asset digest change")


def _plan(args, config, names, read, executable, approved, head_read=None, new_paths=None):
    explicit_approved = set(approved)
    approved = set(approved)
    precedence = config.get("precedence", [])
    if args.precedence is not None:
        precedence = [_safe(p.strip()) for p in args.precedence.split(",")]
    budgets = config.get("pin_only_budgets", {})
    original, docs, updates = {}, {}, {}
    refs = defaultdict(list)
    changed, targets = set(), set()
    for path in sorted(p for p in names if _kind(p)):
        original[path] = read(path)
        docs[path] = _parse_manifest(path, original[path], names, refs)
    if args.add_new:
        pin_candidates = (approved & set(new_paths)) if new_paths is not None else approved
        _add_pins(docs, refs, pin_candidates, changed)
    if args.paths:
        unknown = approved - (refs.keys() - docs.keys())
        _require(not unknown, f"expected referenced asset paths, got {sorted(unknown)}")
    targets.update(explicit_approved & docs.keys())

    approved_assets = {p for p in explicit_approved if not _kind(p)}
    producer_manifests = {r.manifest for entries in refs.values() for r in entries if r.producer}
    if head_read is not None:
        for m_cand in original:
            if m_cand not in producer_manifests and _is_head_producer_manifest(m_cand, head_read(m_cand), names):
                producer_manifests.add(m_cand)
    owner_approved_by_manifest = defaultdict(set)
    for a_path in sorted(approved_assets):
        prods = [r for r in refs.get(a_path, ()) if r.producer]
        if prods:
            owner_approved_by_manifest[_owner(a_path, prods, precedence).manifest].add(a_path)
    if (args.paths or args.staged) and head_read is not None:
        approved -= producer_manifests
        for pm in sorted(producer_manifests):
            if pm in original and head_read(pm) != original[pm]:
                owned_for_pm = owner_approved_by_manifest.get(pm, set())
                _require(bool(owned_for_pm), f"{pm}: unapproved pre-existing subordinate producer drift (sha256/HEAD)")
                _verify_producer_only_approved_asset_changes(pm, original[pm], head_read, owned_for_pm, names)
                approved.add(pm)

    # Each manifest depends on all its referenced paths. Even nested archive
    # manifests must be hashed only after all of their own entries are final.
    order = TopologicalSorter()
    sizes = defaultdict(int)
    for path, entries in refs.items():
        for ref in entries:
            order.add(ref.manifest, path)
    for path in order.static_order():
        if Path(path).name == "ARCHIVE_MANIFEST.json" and "total_bytes" in docs[path]:
            if path in changed:
                docs[path]["total_bytes"] = sizes[path]
            _require(sizes[path] == docs[path]["total_bytes"], f"{path}: total_bytes mismatch")
        if path in changed:
            updates[path] = _serialize(path, docs[path])
        if path not in refs:
            continue
        data = updates.get(path, original.get(path))
        if data is None:
            _require(path in names, f"{path}: missing or gitignored referenced asset")
            data = read(path)
        digest = hashlib.sha256(data).hexdigest()
        entries = refs[path]
        allowed = path in approved or path in changed
        if args.reconcile_shared and path in changed:
            # Reconciliation authorizes only the edits computed here, never
            # pre-existing drift in a pinned JSON file.
            previous = hashlib.sha256(original[path]).hexdigest()
            for ref in entries:
                if "sha256" in ref.row:
                    _require(ref.row["sha256"].lower() == previous, f"{path}: original sha256 mismatch")
        if path.lower().endswith(".glb"):
            spec = budgets.get(path, budgets.get(path.removeprefix("assets/"), {}))
            maximum = spec.get("max_triangles", config.get("default_max_triangles"))
            trim = spec.get("require_trim_streams", False) or any(
                ref.row.get("trimsheet") or ref.row.get("require_trim_streams") for ref in entries)
            try:
                info = inspect_glb(data, trim, maximum)
                _supersede(
                    path,
                    entries,
                    docs,
                    precedence,
                    info,
                    digest,
                    allowed or args.reconcile_shared,
                    changed,
                    original=original,
                    head_read=head_read,
                    explicit_approved=explicit_approved,
                    reconcile_shared=bool(args.reconcile_shared),
                )
                for ref in entries:
                    if allowed and not ref.producer:
                        for field in ("triangles", "triangle_count"):
                            if field in ref.row and _integer(ref.row[field]) != info.triangles:
                                ref.row[field] = info.triangles
                                changed.add(ref.manifest)
                    _validate_geometry(path, ref.row, info)
            except ValueError as exc:
                raise ValueError(f"{path}: GLB {exc}") from exc
        for ref in entries:
            sizes[ref.manifest] += len(data)
            if allowed:
                targets.add(ref.manifest)
            _metadata(path, ref, digest, len(data), executable(path), allowed, docs, changed)
            if allowed and ref.manifest not in approved and ref.manifest in original and ref.manifest in refs:
                orig_m_sha = hashlib.sha256(original[ref.manifest]).hexdigest()
                pin_mismatch = any(
                    "sha256" in mref.row and mref.row["sha256"].lower() != orig_m_sha
                    for mref in refs[ref.manifest]
                )
                if pin_mismatch:
                    if ref.producer:
                        _verify_producer_only_approved_asset_changes(
                            ref.manifest,
                            original[ref.manifest],
                            head_read,
                            owner_approved_by_manifest.get(ref.manifest, set()),
                            names,
                        )
                        approved.add(ref.manifest)
                    else:
                        raise ValueError(f"{ref.manifest}: unapproved pre-existing manifest drift")
    return original, updates, targets | changed, len(refs)


def _replace(file, data, mode):
    fd, temp = tempfile.mkstemp(dir=file.parent, prefix=".wb-manifest-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(fd, mode)
        os.replace(temp, file)
    finally:
        Path(temp).unlink(missing_ok=True)


@contextmanager
def _locked_index(root, entries):
    """Use Git's lockfile as a private index. Publish only after all checks pass."""
    index = Path(os.fsdecode(_git(root, "rev-parse", "--path-format=absolute",
                                  "--git-path", "index").rstrip(b"\n")))
    lock = index.with_name(index.name+".lock")
    with lock.open("xb") as stream:
        try:
            stream.write(index.read_bytes())
            stream.flush()
            os.fchmod(stream.fileno(), stat.S_IMODE(index.stat().st_mode))
            _require(_entries(root, True, lock) == entries, "index changed during preflight")
            yield lock
            os.replace(lock, index)
        except BaseException:
            lock.unlink(missing_ok=True)
            raise


def _apply(root, original, updates, targets, head, index, blob, staged):
    modes = {}
    for path in sorted(targets):
        data = _disk(root, path)
        modes[path] = stat.S_IMODE((root/path).stat().st_mode)
        if staged or head.get(path) != index.get(path):
            mode = "100755" if modes[path] & 0o111 else "100644"
            message = "unstaged manifest edits" if staged else "partially staged manifest"
            _require(path in index and index[path][0] == mode and data == blob(index, path),
                     f"{path}: {message}")
        _require(data == original[path], f"{path}: changed during preflight")
    if not updates:
        return
    journal = []
    try:
        with _locked_index(root, index) if staged else nullcontext() as lock:
            for path, data in updates.items():
                _require(_disk(root, path) == original[path], f"{path}: concurrent modification")
                _replace(root/path, data, modes[path])
                journal.append((path, data))
            if staged:
                _git(root, "update-index", "--add", "--", *updates, index=lock)
                updated = _entries(root, True, lock)
                for path, data in updates.items():
                    _require(blob(updated, path) == data, f"{path}: staged bytes differ")
    except BaseException:
        errors = []
        for path, written_data in reversed(journal):
            try:
                if _disk(root, path) != written_data:
                    errors.append(f"{path}: concurrent edit detected during rollback (preserved current file)")
                    continue
                _replace(root/path, original[path], modes[path])
            except (OSError, ValueError) as exc:
                errors.append(f"{path}: {exc}")
        if errors:
            raise OSError("rollback failed: " + ", ".join(errors))
        raise


def _sync(args, root, blob):
    disk = args.check_working_tree or (args.write and not args.staged)
    head = _entries(root) if not (disk or args.staged) or wbverify.resolve_commit_oid(str(root)) else {}
    index = _entries(root, True) if disk or args.staged else {}
    entries = index if args.staged else head
    names = set(index) if disk else set(entries)
    if disk:
        names.update(os.fsdecode(p) for p in _git(root, "ls-files", "-oz", "--exclude-standard").split(b"\0") if p)

    def read(path):
        return _disk(root, path) if disk else blob(entries, path)

    def executable(path):
        return bool((root/path).stat().st_mode & 0o111) if disk else entries[path][0] == "100755"

    config = {}
    if ".wb.toml" in names or (disk and (root/".wb.toml").exists()):
        config = tomllib.loads(read(".wb.toml").decode()).get("manifests", {})
        _require(wbconf._valid_manifests_table(config), "invalid [manifests] in .wb.toml")
    approved = {_safe(p) for p in args.paths or []}
    new_paths = None
    if args.staged:
        approved = {p for p in index if index[p] != head.get(p)}
        new_paths = set(index) - set(head)
        for path in head.keys() - index.keys():
            _require(not _kind(path), f"{path}: staged manifest deletion")
    head_read = (lambda p: blob(head, p) if p in head else None)
    original, updates, targets, count = _plan(
        args, config, names, read, executable, approved, head_read=head_read, new_paths=new_paths
    )
    if args.write:
        _apply(root, original, updates, targets, head, index, blob, args.staged)
    print(f"{len(original)} manifests, {count} referenced paths checked, {len(updates)} updated")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--precedence", help="Comma-separated paths or basenames, highest priority first")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Verify committed HEAD (default)")
    mode.add_argument("--check-working-tree", action="store_true", help="Verify files on disk")
    mode.add_argument("--write", action="store_true", help="Update manifests for the selected scope")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--paths", nargs="+", help="Repo-relative asset paths")
    scope.add_argument("--staged", action="store_true", help="Sync and stage manifests from index blobs")
    scope.add_argument("--reconcile-shared", action="store_true", help="Copy verified producer records")
    parser.add_argument("--add-new", action="store_true", help="Pin new staged assets in SHA256SUMS.pinned")
    args = parser.parse_args(argv)
    if args.write != bool(args.paths or args.staged or args.reconcile_shared):
        parser.error("--write requires exactly one of --paths, --staged, --reconcile-shared and vice versa")
    if args.add_new and not args.staged:
        parser.error("--add-new requires --write --staged")
    try:
        root = wbverify.resolve_worktree_toplevel(str(args.repo))
        _require(root, "expected a git worktree")
        with _batch(root) as blob:
            _sync(args, Path(root), blob)
        return 0
    except (ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.SubprocessError,
            RecursionError, OverflowError) as exc:
        print(f"wb-manifest-sync: {exc}", file=sys.stderr)
        return 1
