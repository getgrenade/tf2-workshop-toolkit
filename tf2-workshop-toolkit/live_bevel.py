"""
Workshop Toolkit – Live Bevel Module (experimental)

Edges are marked with a float edge attribute. While the live preview is on,
the graphics card rounds those edges directly in the normal map's texture
space, so the 3D viewport shows exactly what gets saved.

  {mat}_normal       → the main normal map, only ever read (flat if missing)
  {mat}_normal_live  → main map + live bevels, shown in the material

The bevel is the one Cycles' Bevel node estimates by tracing rays: the average
normal of the surface inside a sphere, weighted by (1 - distance / radius)^3.
Here that average is integrated over the nearby triangles, without noise. How
it blends into the main map matches bake_tools._compose_bevels.
"""

import math
import time
import traceback

import bpy
from bpy.app.handlers import persistent
from bpy.props import (
    BoolProperty, EnumProperty, FloatProperty, PointerProperty, StringProperty,
)
from bpy.types import Operator, Panel, PropertyGroup

from . import bake_tools
from .reproject import normal_texture

MARK = "tf2_live_bevel"     # edge attribute: radius multiplier, 0 = not marked
AREA = "tf2_live_area"      # face attribute: see _AREA_AUTO etc.
_AREA_AUTO, _AREA_CLEAN, _AREA_KEEP = 0, 1, 2
LIVE_SUFFIX = bake_tools.LIVE_SUFFIX
_ROW = 1536                 # texels per row in the data textures, see item()
_ERROR_HINT = "Stopped, see Window > Toggle System Console"

# Everything below is a cache that can be rebuilt at any time.
_cache = {}                 # material, geo, textures, batch, overlay, ms
_dirty = set()              # what to rebuild on the next tick
_shaders = {}
_draw_handle = None


# ============================================================ #
#                           SHADERS                            #
# ============================================================ #

_DATA = """
vec4 item(sampler2D tex, int i) { return texelFetch(tex, ivec2(i % 1536, i / 1536), 0); }
vec3 unit(vec3 v) { return v / max(length(v), 1e-6); }
"""

_BEVEL_FRAG = _DATA + """
// Integral of (1 - t)^3 t dt; distances are in units of the radius.
float prim(float t) { return t * t * (0.5 + t * (-1.0 + t * (0.75 - 0.2 * t))); }

// Weighted area between a triangle side and the point's projection.
float wedge(vec2 a, vec2 b, float H, float far2, float full)
{
  vec2 d = b - a;
  float len = length(d);
  if (len < 1e-7) return 0.0;
  d /= len;
  float h = a.x * d.y - a.y * d.x;
  float s = h < 0.0 ? -1.0 : 1.0;
  h = max(abs(h), 1e-6);
  float u0 = dot(a, d), u1 = dot(b, d);
  float reach2 = far2 - h * h;
  if (reach2 <= 0.0) return s * full * (atan(u1, h) - atan(u0, h));
  float c = sqrt(reach2);
  float v0 = clamp(u0, -c, c), v1 = clamp(u1, -c, c);
  // Outside the sphere: a plain circular sector.
  float total = full * ((atan(u1, h) - atan(v1, h)) + (atan(v0, h) - atan(u0, h)));
  // Inside it: six-point Gauss integration along the side.
  const float X[3] = float[3](0.2386191861, 0.6612093865, 0.9324695142);
  const float W[3] = float[3](0.4679139346, 0.3607615730, 0.1713244924);
  float mid = 0.5 * (v0 + v1), half_len = 0.5 * (v1 - v0);
  float base = prim(H), tiny = 0.5 * pow(1.0 - H, 3.0), sum = 0.0;
  for (int k = 0; k < 6; k++) {
    float u = mid + half_len * (k < 3 ? X[k] : -X[k - 3]);
    float r2 = h * h + u * u;
    float g = r2 < 1e-4 ? tiny : (prim(sqrt(H * H + r2)) - base) / r2;
    sum += W[k % 3] * g;
  }
  return s * (total + sum * half_len * h);
}

// Sum of nearby normals, weighted by area and distance like the Bevel node.
vec3 rounded(vec3 P, float radius)
{
  vec3 sum = vec3(0.0);
  int first = int(lists.x + 0.5), count = int(lists.y + 0.5);
  for (int i = 0; i < count; i++) {
    int t = int(item(near_tris, (first + i) / 4)[(first + i) % 4] + 0.5) * 6;
    vec4 a4 = item(tris, t), b4 = item(tris, t + 1), c4 = item(tris, t + 2);
    vec3 n = vec3(a4.w, b4.w, c4.w);
    vec3 a = (a4.xyz - P) / radius, b = (b4.xyz - P) / radius, c = (c4.xyz - P) / radius;
    float H = abs(dot(a, n));
    if (H >= 1.0) continue;
    if (any(greaterThan(min(a, min(b, c)), vec3(1.0)))
        || any(lessThan(max(a, max(b, c)), vec3(-1.0)))) continue;
    vec3 x = normalize(abs(n.z) < 0.9 ? cross(n, vec3(0.0, 0.0, 1.0)) : cross(n, vec3(1.0, 0.0, 0.0)));
    vec3 y = cross(n, x);
    vec2 A = vec2(dot(a, x), dot(a, y)), B = vec2(dot(b, x), dot(b, y)), C = vec2(dot(c, x), dot(c, y));
    float area = (B.x - A.x) * (C.y - A.y) - (B.y - A.y) * (C.x - A.x);
    if (abs(area) < 1e-12) continue;
    float far2 = 1.0 - H * H, full = prim(1.0) - prim(H);
    float w = abs(wedge(A, B, H, far2, full) + wedge(B, C, H, far2, full) + wedge(C, A, H, far2, full));
    if (w < 1e-7) continue;
    // Normal at (about) the closest point of the triangle.
    vec3 bary = vec3(B.x * C.y - B.y * C.x, C.x * A.y - C.y * A.x, A.x * B.y - A.y * B.x) / area;
    bary = max(bary, vec3(0.0));
    bary /= bary.x + bary.y + bary.z;
    sum += w * unit(item(tris, t + 3).xyz * bary.x + item(tris, t + 4).xyz * bary.y
                    + item(tris, t + 5).xyz * bary.z);
  }
  return sum;
}

float ease(float d, float start, float end)
{
  float t = clamp((d - start) / max(end - start, 1e-9), 0.0, 1.0);
  return clamp(1.0 - t * t * t * (t * (t * 6.0 - 15.0) + 10.0), 0.0, 1.0);
}

void main()
{
  vec3 hard = unit(v_hard);
  // Distance to the marked edges; the closest ones decide the radius.
  float dist = 1e20, scale = 0.0, weight = 0.0;
  int first = int(lists.z + 0.5), count = int(lists.w + 0.5);
  for (int i = 0; i < count; i++) {
    int e = int(item(near_edges, (first + i) / 4)[(first + i) % 4] + 0.5) * 2;
    vec4 a = item(edges, e);
    vec3 ab = item(edges, e + 1).xyz - a.xyz;
    float t = clamp(dot(v_pos - a.xyz, ab) / max(dot(ab, ab), 1e-20), 0.0, 1.0);
    float d = length(v_pos - a.xyz - t * ab) / base_radius;
    float w = 1.0 / pow(d * d + 1e-4, 2.0);
    dist = min(dist, d);
    scale += a.w * w;
    weight += w;
  }
  float blend = 0.0, close = 0.0;
  vec3 bevel = hard;
  if (count > 0) {
    float radius = scale / weight;   // in units of base_radius
    blend = ease(dist, radius * max(cover, 1.25), radius * (max(cover, 1.25) + blend_width));
    close = blend * cover * radius / (cover * radius + dist);
    if (dist < radius * 1.25) {
      vec3 b = rounded(v_pos, radius * base_radius);
      if (length(b) > 1e-6)
        bevel = unit(hard + (unit(b) - hard) * ease(dist, radius, radius * 1.25) * strength);
    }
  }
  // Inside a cleaned area the main map is ignored; 2 tells the later passes.
  if (frame.z > 0.5) blend = 2.0;
  // Blender's bake defines tangent space in the object's own, unscaled space,
  // from interpolated vectors that are not normalized. This is that basis,
  // moved to world space like a normal (frame.y = 1 / determinant).
  mat3 basis = mat3(v_tangent, cross(v_scaled_normal, v_scaled_tangent) * frame.x * frame.y, v_normal);
  mat3 to_tangent = abs(determinant(basis)) > 1e-12 ? inverse(basis) : mat3(1.0);
  vec3 flip = vec3(1.0, flip_y, 1.0);
  out_bevel = vec4(unit(to_tangent * bevel) * flip * 0.5 + 0.5, blend);
  out_hard = vec4(unit(to_tangent * hard) * flip * 0.5 + 0.5, close);
}
"""

# Continue into the gutter around UV islands, like the bake margin.
_GROW_FRAG = """
void main()
{
  ivec2 p = ivec2(gl_FragCoord.xy), size = textureSize(hard_in, 0);
  out_bevel = texelFetch(bevel_in, p, 0);
  out_hard = texelFetch(hard_in, p, 0);
  if (dot(out_hard.rgb, out_hard.rgb) > 0.0) return;
  const ivec2 D[8] = ivec2[8](ivec2(1, 0), ivec2(-1, 0), ivec2(0, 1), ivec2(0, -1),
                              ivec2(1, 1), ivec2(-1, -1), ivec2(1, -1), ivec2(-1, 1));
  for (int s = 1; s <= padding; s++)
    for (int k = 0; k < 8; k++) {
      ivec2 q = p + D[k] * s;
      if (any(lessThan(q, ivec2(0))) || any(greaterThanEqual(q, size))) continue;
      vec4 h = texelFetch(hard_in, q, 0);
      if (dot(h.rgb, h.rgb) > 0.0) {
        out_hard = h;
        out_bevel = texelFetch(bevel_in, q, 0);
        return;
      }
    }
}
"""

# The GPU version of bake_tools._compose_bevels, see there for the reasoning.
_COMPOSE = _DATA + """
const vec3 UP = vec3(0.0, 0.0, 1.0);

float local_share(sampler2D grid, ivec2 p)
{
  ivec2 size = textureSize(grid, 0);
  vec2 at = clamp((vec2(p) + 0.5) / float(cell) - 0.5, vec2(0.0), vec2(size - 1));
  ivec2 i = ivec2(at);
  vec2 f = at - vec2(i);
  float s[4];
  for (int k = 0; k < 4; k++) {
    vec2 v = texelFetch(grid, min(i + ivec2(k % 2, k / 2), size - 1), 0).xy;
    s[k] = clamp(v.x / (v.y + 1e-6), 0.0, 1.0);
  }
  return mix(mix(s[0], s[1], f.x), mix(s[2], s[3], f.x), f.y);
}

struct Pixel { vec3 main_n; vec3 beveled; vec3 hard; float blend; float priority; bool clean; };

bool load(ivec2 p, out Pixel o)
{
  vec4 b = texelFetch(bevel_in, p, 0), h = texelFetch(hard_in, p, 0);
  o.main_n = unit(texelFetch(base_in, p, 0).rgb * 2.0 - 1.0);
  o.beveled = unit(b.rgb * 2.0 - 1.0);
  o.hard = unit(h.rgb * 2.0 - 1.0);
  o.blend = min(b.a, 1.0);
  o.clean = b.a > 1.5;
  o.priority = h.a;
  return b.a > 0.0;
}
"""

_SUM_FRAG = _COMPOSE + """
void main()
{
  ivec2 first = ivec2(gl_FragCoord.xy) * cell, size = textureSize(base_in, 0);
  vec2 sum = vec2(0.0);
  for (int y = 0; y < cell; y++)
    for (int x = 0; x < cell; x++) {
      ivec2 p = first + ivec2(x, y);
      Pixel o;
      if (any(greaterThanEqual(p, size)) || !load(p, o) || o.clean) continue;
      vec3 bend = o.beveled - o.hard, tilt = o.hard - UP;
      float bend2 = dot(bend, bend);
      if (second == 0) {
        float trust = 1.0 / (1.0 + bend2 / 1e-3);
        sum += vec2(dot(o.main_n - UP, tilt), dot(tilt, tilt)) * trust;
      } else {
        vec3 start = unit(UP + tilt * local_share(grid_in, p));
        vec3 offset = o.main_n - start;
        if (length(offset) < 1.25 * sqrt(bend2) + 0.15) sum += vec2(dot(offset, bend), bend2);
      }
    }
  out_sum = vec4(sum / float(cell * cell), 0.0, 1.0);
}
"""

_BLUR_FRAG = """
void main()
{
  // Three box blurs of five cells in one go.
  const float W[7] = float[7](19.0, 18.0, 15.0, 10.0, 6.0, 3.0, 1.0);
  ivec2 p = ivec2(gl_FragCoord.xy), size = textureSize(grid_in, 0);
  vec2 sum = vec2(0.0);
  for (int k = -6; k <= 6; k++) {
    ivec2 q = p + (vertical == 1 ? ivec2(0, k) : ivec2(k, 0));
    if (any(lessThan(q, ivec2(0))) || any(greaterThanEqual(q, size))) continue;
    sum += texelFetch(grid_in, q, 0).xy * W[abs(k)] / 125.0;
  }
  out_sum = vec4(sum, 0.0, 1.0);
}
"""

_FINAL_FRAG = _COMPOSE + """
float smooth01(float x) { x = clamp(x, 0.0, 1.0); return x * x * (3.0 - 2.0 * x); }

void main()
{
  ivec2 p = ivec2(gl_FragCoord.xy);
  out_color = texelFetch(base_in, p, 0);
  Pixel o;
  if (!load(p, o)) return;
  if (o.clean) {
    out_color.rgb = o.beveled * 0.5 + 0.5;
    return;
  }
  vec3 start = unit(UP + (o.hard - UP) * local_share(grid_in, p));
  start = unit(start + (o.beveled - o.hard) * local_share(grid2_in, p));
  float drop = smooth01((o.priority - 0.3) / 0.2);
  float jump = smooth01((length(o.main_n - start) - 0.3) / 0.3)
             * clamp((o.priority - 0.25) / 0.1, 0.0, 1.0);
  vec3 v = unit(o.main_n + (start - o.main_n) * max(drop, jump));
  vec3 goal = unit(start + (o.beveled - start) * o.blend);
  // Smallest rotation from start to goal, applied to the map's normal.
  float c = dot(start, goal);
  vec3 k = cross(start, goal);
  v = v * c + cross(k, v) + k * dot(k, v) / max(1.0 + c, 1e-3);
  out_color.rgb = clamp(unit(v) * 0.5 + 0.5, 0.0, 1.0);
}
"""


def _shader(name):
    import gpu
    if name in _shaders:
        return _shaders[name]
    info = gpu.types.GPUShaderCreateInfo()
    if name == "bevel":
        varying = gpu.types.GPUStageInterfaceInfo("live_bevel_varying")
        for var in ("v_pos", "v_hard", "v_normal", "v_tangent",
                    "v_scaled_normal", "v_scaled_tangent"):
            varying.smooth("VEC3", var)
        varying.flat("VEC4", "lists")
        varying.flat("VEC4", "frame")
        for i, (kind, attr) in enumerate((
                ("VEC2", "uv"), ("VEC3", "pos"), ("VEC3", "hard_normal"),
                ("VEC3", "normal"), ("VEC3", "tangent"), ("VEC3", "scaled_normal"),
                ("VEC3", "scaled_tangent"), ("VEC3", "signs"), ("VEC4", "ranges"))):
            info.vertex_in(i, kind, attr)
        info.vertex_out(varying)
        for i, tex in enumerate(("tris", "edges", "near_tris", "near_edges")):
            info.sampler(i, "FLOAT_2D", tex)
        for const in ("base_radius", "cover", "blend_width", "strength", "flip_y"):
            info.push_constant("FLOAT", const)
        info.fragment_out(0, "VEC4", "out_bevel")
        info.fragment_out(1, "VEC4", "out_hard")
        info.vertex_source("""void main() {
            v_pos = pos; v_hard = hard_normal; v_normal = normal; v_tangent = tangent;
            v_scaled_normal = scaled_normal; v_scaled_tangent = scaled_tangent;
            lists = ranges; frame = vec4(signs, 0.0);
            gl_Position = vec4(uv * 2.0 - 1.0, 0.0, 1.0); }""")
        info.fragment_source(_BEVEL_FRAG)
    else:
        samplers, consts, outs, code = {
            "grow": (("bevel_in", "hard_in"), ("padding",),
                     ("out_bevel", "out_hard"), _GROW_FRAG),
            "sum": (("bevel_in", "hard_in", "base_in", "grid_in"), ("cell", "second"),
                    ("out_sum",), _SUM_FRAG),
            "blur": (("grid_in",), ("vertical",), ("out_sum",), _BLUR_FRAG),
            "final": (("bevel_in", "hard_in", "base_in", "grid_in", "grid2_in"), ("cell",),
                      ("out_color",), _FINAL_FRAG),
        }[name]
        info.vertex_in(0, "VEC2", "pos")
        for i, tex in enumerate(samplers):
            info.sampler(i, "FLOAT_2D", tex)
        for const in consts:
            info.push_constant("INT", const)
        for i, out in enumerate(outs):
            info.fragment_out(i, "VEC4", out)
        info.vertex_source("void main() { gl_Position = vec4(pos, 0.0, 1.0); }")
        info.fragment_source(code)
    _shaders[name] = gpu.shader.create_from_info(info)
    return _shaders[name]


def _texture(size, data=None):
    import gpu
    import numpy as np
    if data is None:
        return gpu.types.GPUTexture(size, format="RGBA32F")
    buffer = gpu.types.Buffer("FLOAT", size[0] * size[1] * 4)
    np.array(buffer, copy=False)[:] = data.reshape(-1)
    return gpu.types.GPUTexture(size, format="RGBA32F", data=buffer)


def _data_texture(rows):
    """Upload (n, 4) floats, wrapped to fit the maximum texture size."""
    import numpy as np
    height = max(1, math.ceil(len(rows) / _ROW))
    data = np.zeros((height * _ROW, 4), dtype=np.float32)
    data[:len(rows)] = rows
    return _texture((_ROW, height), data)


def _index_texture(index):
    import numpy as np
    rows = np.zeros((max(1, math.ceil(len(index) / 4)), 4), dtype=np.float32)
    rows.reshape(-1)[:len(index)] = index
    return _data_texture(rows)


def _pass(name, targets, samplers, constants, batch=None):
    """Draw one pass into the target textures."""
    import gpu
    from gpu_extras.batch import batch_for_shader
    shader = _shader(name)
    if batch is None:
        batch = batch_for_shader(shader, "TRI_STRIP",
                                 {"pos": [(-1, -1), (1, -1), (-1, 1), (1, 1)]})
    framebuffer = gpu.types.GPUFrameBuffer(color_slots=targets)
    with framebuffer.bind():
        framebuffer.viewport_set(0, 0, targets[0].width, targets[0].height)
        framebuffer.clear(color=(0.0, 0.0, 0.0, 0.0))
        shader.bind()
        for key, tex in samplers.items():
            shader.uniform_sampler(key, tex)
        for key, value in constants.items():
            setter = shader.uniform_int if isinstance(value, int) else shader.uniform_float
            setter(key, value)
        batch.draw(shader)


# ============================================================ #
#                        READING MESHES                        #
# ============================================================ #

def _get(collection, attribute, width, dtype):
    import numpy as np
    out = np.empty(len(collection) * width, dtype=dtype)
    collection.foreach_get(attribute, out)
    return out.reshape((-1, width)) if width > 1 else out


def _shells(vert_count, edges):
    """Label vertices by the connected piece they belong to."""
    import numpy as np
    label = np.arange(vert_count)
    while len(edges):
        a, b = label[edges[:, 0]], label[edges[:, 1]]
        low = np.minimum(a, b)
        new = label.copy()
        np.minimum.at(new, a, low)
        np.minimum.at(new, b, low)
        while not np.array_equal(new, new[new]):
            new = new[new]
        if np.array_equal(new, label):
            break
        label = new
    return label


def _enclosed(mesh, marked):
    """
    Per face: how much of the mesh's area lies in the piece of surface that
    marked edges cut out around it; infinite if they don't cut anything off.
    """
    import numpy as np
    count = len(mesh.polygons)
    edge = _get(mesh.loops, "edge_index", 1, np.int32)
    face = np.repeat(np.arange(count), _get(mesh.polygons, "loop_total", 1, np.int32))
    order = np.argsort(edge, kind="stable")
    edge, face = edge[order], face[order]
    shared = edge[1:] == edge[:-1]
    pairs = np.stack((face[:-1], face[1:]), axis=1)[shared]
    open_edge = ~np.isin(edge[1:][shared], marked)
    piece = _shells(count, pairs[open_edge])
    shell = _shells(count, pairs)
    area = _get(mesh.polygons, "area", 1, np.float32).astype(np.float64)
    size = np.bincount(piece, weights=area, minlength=count)[piece]
    # A shell in one piece keeps the same label for all of its faces.
    split = np.bincount(shell, weights=piece != shell, minlength=count)[shell] > 0
    return np.where(split, size / max(area.sum(), 1e-20), np.inf).astype(np.float32)


def _tangents(points, uvs, positions, normals):
    """
    MikkTSpace tangents and signs per corner of separate triangles, as Cycles
    computes them. Needs a triangulated mesh: n-gons aren't supported.
    """
    import numpy as np
    mesh = bpy.data.meshes.new("_wstk_live_tangents")
    try:
        mesh.vertices.add(len(positions))
        mesh.vertices.foreach_set("co", positions.reshape(-1))
        mesh.loops.add(len(points))
        mesh.loops.foreach_set("vertex_index", points)
        mesh.polygons.add(len(points) // 3)
        mesh.polygons.foreach_set("loop_start", np.arange(0, len(points), 3, dtype=np.int32))
        mesh.update(calc_edges=True)
        mesh.uv_layers.new(name="UVMap")
        mesh.uv_layers[0].uv.foreach_set("vector", uvs.reshape(-1))
        mesh.normals_split_custom_set(normals.tolist())
        mesh.calc_tangents(uvmap="UVMap")
        return (_get(mesh.loops, "tangent", 3, np.float32),
                _get(mesh.loops, "bitangent_sign", 1, np.float32))
    finally:
        bpy.data.meshes.remove(mesh)


def _read_object(obj, material, depsgraph):
    """World-sized triangles of obj that use material, or None."""
    import numpy as np
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        if mesh is None or not mesh.polygons or not mesh.uv_layers.active:
            return None
        mesh.calc_loop_triangles()
        corners = _get(mesh.loop_triangles, "loops", 3, np.int32)
        faces = _get(mesh.loop_triangles, "polygon_index", 1, np.int32)
        if len(obj.material_slots) > 1:
            slots = [i for i, slot in enumerate(obj.material_slots) if slot.material == material]
            used = np.isin(_get(mesh.loop_triangles, "material_index", 1, np.int32), slots)
            corners, faces = corners[used], faces[used]
        corners = corners.reshape(-1)
        # The object's location doesn't matter, its scale does.
        matrix = np.array(obj.matrix_world.to_3x3(), dtype=np.float32)
        side = np.linalg.det(matrix)
        if not len(corners) or abs(side) < 1e-12:
            return None
        inverse = np.linalg.inv(matrix)

        points = _get(mesh.loops, "vertex_index", 1, np.int32)[corners]
        local = _get(mesh.vertices, "co", 3, np.float32)
        edge_verts = _get(mesh.edges, "vertices", 2, np.int32)
        uvs = _get(mesh.uv_layers.active.uv, "vector", 2, np.float32)[corners]
        normals = _get(mesh.corner_normals, "vector", 3, np.float32)[corners]

        marks = np.zeros(len(mesh.edges), dtype=np.float32)
        attribute = mesh.attributes.get(MARK)
        if attribute is not None and attribute.domain == "EDGE" and len(marks):
            attribute.data.foreach_get("value", marks)
        marked = np.flatnonzero(marks > 0.0)
        hard = normals
        enclosed = np.full(len(mesh.polygons), np.inf, dtype=np.float32)
        choice = np.zeros(len(mesh.polygons), dtype=np.int32)
        attribute = mesh.attributes.get(AREA)
        if attribute is not None and attribute.domain == "FACE":
            attribute.data.foreach_get("value", choice)
        if len(marked):
            enclosed = _enclosed(mesh, marked)
            # Only this evaluated copy gets sharp edges, never the object.
            bake_tools._sharpen_mesh(mesh, marked.tolist())
            hard = _get(mesh.corner_normals, "vector", 3, np.float32)[corners]

        tangents, signs = _tangents(points, uvs, local, normals)
        world = local @ matrix.T
        shell = _shells(len(local), edge_verts)
        return {
            "pos": world[points].reshape((-1, 3, 3)),
            "uv": uvs.reshape((-1, 3, 2)),
            "hard": bake_tools._unit(hard @ inverse).reshape((-1, 3, 3)),
            # The object-space basis and its two transforms, see the shader.
            "normal": (normals @ inverse).reshape((-1, 3, 3)),
            "tangent": (tangents @ inverse).reshape((-1, 3, 3)),
            "scaled_normal": (normals @ matrix.T).reshape((-1, 3, 3)),
            "scaled_tangent": (tangents @ matrix.T).reshape((-1, 3, 3)),
            "signs": np.stack((signs, np.full(len(signs), 1.0 / side, np.float32)),
                              axis=1).reshape((-1, 3, 2)),
            "shell": shell[points[::3]],
            "enclosed": enclosed[faces],
            "choice": choice[faces],
            "edges": world[edge_verts[marked]],
            "marks": marks[marked],
            "edge_shell": shell[edge_verts[marked][:, 0]],
            "lines": local[edge_verts[marked]].reshape((-1, 3)),
        }
    finally:
        evaluated.to_mesh_clear()


def _has_marks(obj):
    if obj.mode == "EDIT":
        import bmesh
        return bmesh.from_edit_mesh(obj.data).edges.layers.float.get(MARK) is not None
    return MARK in obj.data.attributes


def _read_scene(context, material):
    """Collect every object textured by material. Returns (geo, overlay lines)."""
    import numpy as np
    depsgraph = context.evaluated_depsgraph_get()
    parts, overlay, shells = [], {}, 0
    for obj in context.scene.objects:
        if obj.type != "MESH" or all(s.material != material for s in obj.material_slots):
            continue
        # Unmarked objects only keep others' gutters off their pixels.
        if not _has_marks(obj) and (bake_tools._is_high(obj) or not obj.visible_get()
                                    or len(obj.data.polygons) > 50000):
            continue
        part = _read_object(obj, material, depsgraph)
        if part is None:
            continue
        part["shell"] = part["shell"] + shells
        part["edge_shell"] = part["edge_shell"] + shells
        shells = int(part["shell"].max(initial=shells)) + 1
        shells = max(shells, int(part["edge_shell"].max(initial=0)) + 1)
        lines = part.pop("lines")
        if len(lines):
            overlay[obj.name] = lines
        parts.append(part)
    if not parts:
        return None, overlay
    return {key: np.concatenate([part[key] for part in parts]) for key in parts[0]}, overlay


def _box_gap2(low_a, high_a, low_b, high_b):
    """Squared gaps between boxes a (n, 3) and b (m, 3) → (n, m)."""
    import numpy as np
    gap = np.maximum(low_a[:, None] - high_b[None], low_b[None] - high_a[:, None])
    return np.sum(np.maximum(gap, 0.0) ** 2, axis=2)


def _near_lists(geo, radius, reach):
    """
    Per triangle: which triangles and which marked edges can matter to its
    pixels. Returns (ranges (n, 4), triangle indices, edge indices).
    """
    import numpy as np
    pos, seg = geo["pos"], geo["edges"]
    widest = float(geo["marks"].max())
    low, high = pos.min(axis=1), pos.max(axis=1)
    ranges = np.zeros((len(pos), 4), dtype=np.float32)
    lists = {0: [], 2: []}
    used = {0: 0, 2: 0}

    def fill(rows, slot, mask):
        counts = mask.sum(axis=1)
        ranges[rows, slot] = used[slot] + np.cumsum(counts) - counts
        ranges[rows, slot + 1] = counts
        lists[slot].append(np.nonzero(mask)[1])
        used[slot] += int(counts.sum())

    beveled = np.zeros(len(pos), dtype=bool)
    chunk = max(1, 2000000 // len(seg))
    for i in range(0, len(pos), chunk):
        rows = np.arange(i, min(i + chunk, len(pos)))
        gap2 = _box_gap2(low[rows], high[rows], seg.min(axis=1), seg.max(axis=1))
        same = geo["shell"][rows, None] == geo["edge_shell"][None]
        fill(rows, 2, same & (gap2 < (reach * widest) ** 2))
        beveled[rows] = (same & (gap2 < (radius * 1.25 * widest) ** 2)).any(axis=1)

    # Surface that a beveled pixel averages is within another radius.
    active = np.flatnonzero(beveled)
    chunk = max(1, 2000000 // len(pos))
    for i in range(0, len(active), chunk):
        rows = active[i:i + chunk]
        gap2 = _box_gap2(low[rows], high[rows], low, high)
        same = geo["shell"][rows, None] == geo["shell"][None]
        fill(rows, 0, same & (gap2 < (radius * widest) ** 2))
    joined = [np.concatenate(lists[slot]) if lists[slot] else np.zeros(0) for slot in (0, 2)]
    return ranges, *joined


# ============================================================ #
#                          COMPUTING                           #
# ============================================================ #

def _round_up(value):
    """Round up in steps of 1.5x, so dragging a slider rarely needs new lists."""
    return 1.5 ** math.ceil(math.log(max(value, 1e-9), 1.5) - 1e-6)


def _bevel_batch(geo, settings):
    """Upload the geometry and the neighbor lists, where they changed."""
    import numpy as np
    from gpu_extras.batch import batch_for_shader
    if "tris_tex" not in _cache:
        pos = geo["pos"]
        rows = np.zeros((len(pos), 6, 4), dtype=np.float32)
        rows[:, :3, :3], rows[:, 3:, :3] = pos, geo["hard"]
        rows[:, :3, 3] = bake_tools._unit(np.cross(pos[:, 1] - pos[:, 0], pos[:, 2] - pos[:, 0]))
        _cache["tris_tex"] = _data_texture(rows.reshape((-1, 4)))
        edges = np.zeros((len(geo["edges"]), 2, 4), dtype=np.float32)
        edges[:, :, :3] = geo["edges"]
        edges[:, :, 3] = geo["marks"][:, None]
        _cache["edges_tex"] = _data_texture(edges.reshape((-1, 4)))
    reach = settings.radius * (max(settings.cover, 1.25) + settings.blend)
    key = (_round_up(settings.radius), _round_up(reach))
    clean = geo["choice"] == _AREA_CLEAN
    if settings.clean:
        clean |= (geo["choice"] == _AREA_AUTO) & (geo["enclosed"] <= settings.clean_size)
    signs = np.dstack((geo["signs"], np.repeat(clean[:, None], 3, axis=1))).astype(np.float32)
    if _cache.get("lists_key") != key or not np.array_equal(_cache.get("clean"), clean):
        ranges, tris, edges = _near_lists(geo, *key)
        _cache["clean"] = clean
        _cache["near_tris_tex"] = _index_texture(tris)
        _cache["near_edges_tex"] = _index_texture(edges)
        # Where UVs overlap, triangles near marked edges are drawn last.
        order = np.argsort((ranges[:, 1] + ranges[:, 3] > 0) | clean, kind="stable")

        def corners(values):
            return np.ascontiguousarray(
                values[order].reshape((-1, values.shape[-1])), dtype=np.float32)

        _cache["batch"] = batch_for_shader(_shader("bevel"), "TRIS", {
            "uv": corners(geo["uv"]), "pos": corners(geo["pos"]),
            "hard_normal": corners(geo["hard"]),
            **{key: corners(geo[key]) for key in
               ("normal", "tangent", "scaled_normal", "scaled_tangent")},
            "signs": corners(signs),
            "ranges": corners(np.repeat(ranges[:, None], 3, axis=1)),
        })
        _cache["lists_key"] = key
    return _cache["batch"]


def compute(geo, base_tex, settings, flip_y, padding, layers=False):
    """
    Run all GPU passes. Returns float pixels (h, w, 4); with layers=True also
    the bevel and hard normals, in the format bake_tools._compose_bevels takes.
    """
    import gpu
    import numpy as np
    size = (base_tex.width, base_tex.height)
    gpu.state.blend_set("NONE")
    gpu.state.depth_test_set("NONE")
    gpu.state.face_culling_set("NONE")

    if _cache.get("targets_size") != size:
        cell = max(1, max(size) // 128)
        grid = (size[0] // cell + 1, size[1] // cell + 1)
        _cache["targets"] = ([_texture(size) for _ in range(5)],
                             [_texture(grid) for _ in range(4)], cell)
        _cache["targets_size"] = size
    (bevel0, hard0, bevel, hard, out), (grid0, grid1, share1, share2), cell = _cache["targets"]

    batch = _bevel_batch(geo, settings)
    _pass("bevel", (bevel0, hard0), {
        "tris": _cache["tris_tex"], "edges": _cache["edges_tex"],
        "near_tris": _cache["near_tris_tex"], "near_edges": _cache["near_edges_tex"],
    }, {
        "base_radius": float(settings.radius), "cover": float(settings.cover),
        "blend_width": float(settings.blend), "strength": float(settings.strength),
        "flip_y": -1.0 if flip_y else 1.0,
    }, batch)
    _pass("grow", (bevel, hard), {"bevel_in": bevel0, "hard_in": hard0},
          {"padding": max(2, int(padding))})
    maps = {"bevel_in": bevel, "hard_in": hard, "base_in": base_tex}
    for second, (before, share) in enumerate(((share2, share1), (share1, share2))):
        _pass("sum", (grid0,), {**maps, "grid_in": before}, {"cell": cell, "second": second})
        _pass("blur", (grid1,), {"grid_in": grid0}, {"vertical": 0})
        _pass("blur", (share,), {"grid_in": grid1}, {"vertical": 1})
    _pass("final", (out,), {**maps, "grid_in": share1, "grid2_in": share2}, {"cell": cell})

    def read(texture):
        return np.array(texture.read(), dtype=np.float32, copy=False).reshape((size[1], size[0], 4))

    return (read(out), read(bevel), read(hard)) if layers else read(out)


# ============================================================ #
#                      LIVE PREVIEW SESSION                    #
# ============================================================ #

def _main_map(material):
    """The normal map to bevel on top of, or None for a flat one."""
    image = bpy.data.images.get(f"{material.name}_normal")
    if image is None:
        node = normal_texture(material)
        image = node.image if node else None
        if image is not None and image.name.endswith(LIVE_SUFFIX):
            image = None
    return image if image is not None and image.size[0] else None


def _is_directx(material):
    """Whether the material reads its normal map with green pointing down."""
    nodes = material.node_tree.nodes if material.node_tree else ()
    for node in nodes:
        if node.type == "NORMAL_MAP":
            return (getattr(node, "convention", "OPENGL") == "DIRECTX"
                    or any(n.label in {"_asset_normal_flip_g", "_reproject_normal_flip_g"}
                           for n in nodes))
    return bpy.context.scene.bake_props.swizzle_y == "MINUS"


def _show(material, image):
    """Put image in the material's normal map node, adding one if needed."""
    node = normal_texture(material)
    if node is not None:
        if node.image != image:
            node.image = image
        return
    from .asset_manager import _wire_normal_image_to_material
    directx = _is_directx(material)
    material.use_nodes = True
    _wire_normal_image_to_material(material, image)
    for item in material.node_tree.nodes:
        if item.label == "_asset_normal_map" and hasattr(item, "convention"):
            item.convention = "DIRECTX" if directx else "OPENGL"
    material["tf2_live_added_nodes"] = True


def _same_geo(a, b):
    import numpy as np
    return (a is not None and b is not None
            and all(np.array_equal(a[key], b[key]) for key in a))


def refresh(context, wanted=("geometry", "base")):
    """Recompute the live map now and return its image."""
    import numpy as np
    settings = context.scene.live_bevel
    material = settings.material
    if material is None:
        return None
    started = time.perf_counter()
    if _cache.get("material") != material.name:
        _cache.clear()
        _cache["material"] = material.name

    if "geometry" in wanted or "geo" not in _cache:
        geo, _cache["overlay"] = _read_scene(context, material)
        if "geo" not in _cache or not _same_geo(geo, _cache["geo"]):
            for key in ("tris_tex", "edges_tex", "lists_key"):
                _cache.pop(key, None)
            _cache["geo"] = geo
        elif wanted == {"geometry"}:
            # E.g. only the selection changed.
            image = bpy.data.images.get(f"{material.name}_normal{LIVE_SUFFIX}")
            if image is not None:
                return image

    main = _main_map(material)
    size = tuple(main.size) if main else bake_tools._resolve_size(context.scene.bake_props)
    key = (main.name if main else "", size)
    if "base" in wanted or _cache.get("base_key") != key:
        if main:
            # The material shows the live map instead; don't lose this on save.
            main.use_fake_user = True
            pixels = bake_tools._read_pixels(main)
        else:
            pixels = np.empty((size[1], size[0], 4), dtype=np.float32)
            pixels[:] = (0.5, 0.5, 1.0, 1.0)
        _cache["base_tex"], _cache["base_key"] = _texture(size, pixels), key

    image = bake_tools._ensure_image(f"{material.name}_normal{LIVE_SUFFIX}", *size,
                                     is_hdr=bool(main and main.is_float))
    image.use_fake_user = True
    geo = _cache["geo"]
    if geo is not None and len(geo["marks"]):
        pixels = compute(geo, _cache["base_tex"], settings, _is_directx(material),
                         context.scene.bake_props.bake_padding)
    else:
        pixels = np.array(_cache["base_tex"].read(), dtype=np.float32, copy=False)
    bake_tools._write_pixels(image, pixels)
    _cache["ms"] = (time.perf_counter() - started) * 1000.0
    return image


def _preview_rendering():
    """
    Blender draws material icons on another thread. Replacing the pixels of an
    image it is using at that moment crashes Blender, so updates have to wait.
    """
    return not bpy.app.background and bpy.app.is_job_running("RENDER_PREVIEW")


def request(*what):
    """Update the preview as soon as Blender is idle; many calls become one."""
    _dirty.update(what or ("settings",))
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=0.0)


def _tick():
    context = bpy.context
    settings = getattr(context.scene, "live_bevel", None)
    if settings is None or not settings.enabled:
        _dirty.clear()
        return None
    if _preview_rendering():
        return 0.01
    wanted = set(_dirty)
    _dirty.clear()
    try:
        image = refresh(context, wanted)
        if image is None:
            settings.enabled = False
        elif "show" in wanted:
            _show(settings.material, image)
    except Exception:
        traceback.print_exc()
        settings.enabled = False
        settings.error = _ERROR_HINT
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {"VIEW_3D", "IMAGE_EDITOR"}:
                area.tag_redraw()
    return None


def main_map_baked(image):
    """Called by bake_tools after a main bake, which also re-links the map."""
    settings = bpy.context.scene.live_bevel
    if settings.enabled and settings.material and image == _main_map(settings.material):
        request("base", "show")


def start(context, material):
    settings = context.scene.live_bevel
    if settings.enabled and settings.material != material:
        stop(context)
    if not settings.enabled:
        node = normal_texture(material)
        shown = node.image if node else None
        settings.previous = shown.name if shown and not shown.name.endswith(LIVE_SUFFIX) else ""
    settings.material = material
    settings.error = ""
    settings.enabled = True
    if _preview_rendering():
        request("geometry", "base", "show")
    else:
        _show(material, refresh(context))
    # Solid shading doesn't show normal maps.
    space = context.space_data
    if space is not None and space.type == "VIEW_3D" and space.shading.type in {"SOLID", "WIREFRAME"}:
        space.shading.type = "MATERIAL"


def stop(context):
    """Go back to the map that was shown before."""
    settings = context.scene.live_bevel
    settings.enabled = False
    material = settings.material
    _cache.clear()
    if material is None:
        return
    node = normal_texture(material)
    if node is None or not node.image.name.endswith(LIVE_SUFFIX):
        return
    image = bpy.data.images.get(settings.previous) or _main_map(material)
    if image is not None:
        node.image = image
    elif material.get("tf2_live_added_nodes"):
        for item in list(material.node_tree.nodes):
            if item.label in {"_asset_normal_map", "_asset_normal_tex", "_asset_normal_flip_g"}:
                material.node_tree.nodes.remove(item)
    if "tf2_live_added_nodes" in material:
        del material["tf2_live_added_nodes"]


@persistent
def _on_depsgraph(scene, depsgraph):
    settings = getattr(scene, "live_bevel", None)
    if settings is None or not settings.enabled or settings.material is None:
        return
    for update in depsgraph.updates:
        item = update.id.original
        if (isinstance(item, bpy.types.Object) and item.type == "MESH"
                and (update.is_updated_geometry or update.is_updated_transform)
                and any(slot.material == settings.material for slot in item.material_slots)):
            request("geometry")
            return


@persistent
def _on_undo(*_args):
    request("geometry", "base")


@persistent
def _on_load(*_args):
    _cache.clear()
    request("geometry", "base")


@persistent
def _on_save(*_args):
    """Keep the preview in the .blend, so it also shows without the add-on."""
    settings = getattr(bpy.context.scene, "live_bevel", None)
    if settings is None or settings.material is None:
        return
    image = bpy.data.images.get(f"{settings.material.name}_normal{LIVE_SUFFIX}")
    if image is not None and image.is_dirty:
        try:
            image.pack()
        except RuntimeError:
            traceback.print_exc()


_HANDLERS = (
    ("depsgraph_update_post", _on_depsgraph),
    ("undo_post", _on_undo), ("redo_post", _on_undo),
    ("load_post", _on_load), ("save_pre", _on_save),
)


def _draw_marked_edges():
    """Show marked edges while editing, since the mark itself is invisible."""
    import gpu
    from gpu_extras.batch import batch_for_shader
    context = bpy.context
    settings = getattr(context.scene, "live_bevel", None)
    obj = context.object
    if (settings is None or not settings.enabled or not settings.show_marks or obj is None
            or obj.mode != "EDIT" or not context.space_data.overlay.show_overlays):
        return
    lines = _cache.get("overlay", {}).get(obj.name)
    if lines is None or not len(lines):
        return
    shader = gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR")
    batch = batch_for_shader(shader, "LINES", {"pos": lines})
    shader.bind()
    shader.uniform_float("viewportSize", gpu.state.viewport_get()[2:])
    shader.uniform_float("lineWidth", 3.0)
    shader.uniform_float("color", (0.1, 0.8, 1.0, 0.8))
    gpu.state.blend_set("ALPHA")
    gpu.state.depth_test_set("LESS_EQUAL")
    with gpu.matrix.push_pop():
        gpu.matrix.multiply_matrix(obj.matrix_world)
        batch.draw(shader)
    gpu.state.depth_test_set("NONE")
    gpu.state.blend_set("NONE")


# ============================================================ #
#                          PROPERTIES                          #
# ============================================================ #

def _changed(self, _context):
    if self.enabled:
        request()


class LIVEBEVEL_Props(PropertyGroup):
    enabled: BoolProperty(default=False)
    material: PointerProperty(type=bpy.types.Material)
    previous: StringProperty()
    error: StringProperty()
    radius: FloatProperty(
        name="Radius", default=0.05, min=0.0001, soft_max=1.0, step=1, precision=4,
        update=_changed, description="Width of the rounded edge, in Blender units",
    )
    strength: FloatProperty(
        name="Strength", default=1.0, min=0.0, max=1.0, subtype="FACTOR", update=_changed,
        description="How round the edge looks. Lower keeps some of the hard edge",
    )
    cover: FloatProperty(
        name="Cover", default=1.5, min=1.0, soft_max=5.0, max=50.0, step=10, precision=1,
        update=_changed,
        description="How far from the edge the bevel fully hides the main normal map, "
                    "as a multiple of Radius",
    )
    blend: FloatProperty(
        name="Blend", default=10.0, min=0.0, soft_max=20.0, max=100.0, step=10, precision=1,
        update=_changed,
        description="How far past that the shading eases into the main normal map, "
                    "as a multiple of Radius",
    )
    clean: BoolProperty(
        name="Clean Inside", default=False, update=_changed,
        description="Ignore the main normal map in areas completely surrounded by marked "
                    "edges, leaving only clean shading and the bevels",
    )
    clean_size: FloatProperty(
        name="Max Size", default=0.25, min=0.001, max=1.0, subtype="FACTOR", update=_changed,
        description="Leave larger areas alone, as a share of the mesh's surface. Otherwise one "
                    "loop around a mesh would also clean everything on one side of it",
    )
    show_marks: BoolProperty(
        name="Show Marked Edges", default=True,
        description="Draw marked edges in blue in Edit Mode",
    )


# ============================================================ #
#                          OPERATORS                           #
# ============================================================ #

def _live_material(context):
    obj = context.active_object
    if obj is None or obj.type != "MESH":
        return None
    return obj.active_material or next((s.material for s in obj.material_slots if s.material), None)


def _ready(cls, context):
    if _live_material(context) is None:
        cls.poll_message_set("Select a low-poly mesh that has a material")
        return False
    if not context.active_object.data.uv_layers:
        cls.poll_message_set("The mesh has no UV map")
        return False
    return True


def _start_or_report(operator, context):
    try:
        start(context, _live_material(context))
    except Exception as error:
        traceback.print_exc()
        stop(context)
        operator.report({"ERROR"}, f"Live bevel failed: {error}")
        return {"CANCELLED"}
    return {"FINISHED"}


class LIVEBEVEL_OT_Toggle(Operator):
    """Show live bevels on the marked edges, or go back to the map shown before"""
    bl_idname = "livebevel.toggle"
    bl_label = "Live Preview"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        return context.scene.live_bevel.enabled or _ready(cls, context)

    def execute(self, context):
        if context.scene.live_bevel.enabled:
            stop(context)
            return {"FINISHED"}
        return _start_or_report(self, context)


class LIVEBEVEL_OT_Mark(Operator):
    """Bevel the selected edges (face mode: the boundary of the selected faces) and show them live. Sharp edges and shading of the mesh stay as they are"""
    bl_idname = "livebevel.mark"
    bl_label = "Mark Bevel"
    bl_options = {"REGISTER", "UNDO"}

    size: FloatProperty(
        name="Size", default=1.0, min=0.05, soft_max=4.0, max=20.0, step=10,
        description="Radius of these edges relative to the Radius setting",
    )
    clear: BoolProperty(default=False, options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def description(cls, _context, properties):
        return "Remove the bevel from the selected edges" if properties.clear else cls.__doc__

    @classmethod
    def poll(cls, context):
        if not _ready(cls, context):
            return False
        if context.active_object.mode != "EDIT":
            cls.poll_message_set("Enter Edit Mode and select edges")
            return False
        return True

    def execute(self, context):
        import bmesh
        faces_only = tuple(context.tool_settings.mesh_select_mode) == (False, False, True)
        count = 0
        for obj in context.objects_in_mode_unique_data:
            if obj.type != "MESH":
                continue
            bm = bmesh.from_edit_mesh(obj.data)
            # Adding a layer invalidates edges fetched before it.
            layer = bm.edges.layers.float.get(MARK) or bm.edges.layers.float.new(MARK)
            for edge in bm.edges:
                if not edge.select:
                    continue
                if (faces_only and not self.clear
                        and sum(face.select for face in edge.link_faces) != 1):
                    continue
                edge[layer] = 0.0 if self.clear else self.size
                count += 1
            bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
        if not count:
            self.report({"ERROR"}, "Select some edges first")
            return {"CANCELLED"}
        if self.clear and not context.scene.live_bevel.enabled:
            return {"FINISHED"}
        return _start_or_report(self, context)


class LIVEBEVEL_OT_Area(Operator):
    bl_idname = "livebevel.area"
    bl_label = "Clean or Keep Area"
    bl_options = {"REGISTER", "UNDO"}

    action: EnumProperty(items=[
        ("CLEAN", "Clean Area", "Ignore the main normal map between the marked edges around "
                                "the selected faces, whatever the size"),
        ("KEEP", "Keep Detail", "Never clean the area between the marked edges around the "
                                "selected faces"),
        ("AUTO", "Automatic", "Let Clean Inside and Max Size decide for the area around the "
                              "selected faces again"),
    ])

    @classmethod
    def description(cls, _context, properties):
        return properties.bl_rna.properties["action"].enum_items[properties.action].description

    @classmethod
    def poll(cls, context):
        if not _ready(cls, context):
            return False
        if context.active_object.mode != "EDIT":
            cls.poll_message_set("Enter Edit Mode and select a face inside the area")
            return False
        return True

    def execute(self, context):
        import bmesh
        value = {"CLEAN": _AREA_CLEAN, "KEEP": _AREA_KEEP, "AUTO": _AREA_AUTO}[self.action]
        count = 0
        for obj in context.objects_in_mode_unique_data:
            if obj.type != "MESH":
                continue
            bm = bmesh.from_edit_mesh(obj.data)
            # Adding a layer invalidates faces fetched before it.
            layer = bm.faces.layers.int.get(AREA) or bm.faces.layers.int.new(AREA)
            marks = bm.edges.layers.float.get(MARK)
            found = {face for face in bm.faces if face.select}
            queue = list(found)
            while queue:
                for edge in queue.pop().edges:
                    if marks and edge[marks] > 0.0:
                        continue
                    for face in edge.link_faces:
                        if face not in found:
                            found.add(face)
                            queue.append(face)
            for face in found:
                face[layer] = value
            count += len(found)
            bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
        if not count:
            self.report({"ERROR"}, "Select a face inside the area first")
            return {"CANCELLED"}
        self.report({"INFO"}, f"Area of {count} face(s)")
        return {"FINISHED"}


class LIVEBEVEL_OT_Select(Operator):
    """Select all marked edges, e.g. to bake them with Cycles instead"""
    bl_idname = "livebevel.select"
    bl_label = "Select Marked Edges"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.mode == "EDIT"

    def execute(self, context):
        import bmesh
        context.tool_settings.mesh_select_mode = (False, True, False)
        bpy.ops.mesh.select_all(action="DESELECT")
        for obj in context.objects_in_mode_unique_data:
            if obj.type != "MESH":
                continue
            bm = bmesh.from_edit_mesh(obj.data)
            layer = bm.edges.layers.float.get(MARK)
            for edge in bm.edges if layer else ():
                if edge[layer] > 0.0 and not edge.hide:
                    edge.select_set(True)
            bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
        return {"FINISHED"}


class LIVEBEVEL_OT_Bake(Operator):
    """Save the normal map with its live bevels to /bakes/, exactly as previewed. The main normal map is not changed"""
    bl_idname = "livebevel.bake"
    bl_label = "Save Live Bevels"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        if not context.scene.live_bevel.enabled:
            cls.poll_message_set("Turn on Live Preview first")
            return False
        if not bpy.data.is_saved:
            cls.poll_message_set("Save the .blend first")
            return False
        return True

    def execute(self, context):
        material = context.scene.live_bevel.material
        image = material and bpy.data.images.get(f"{material.name}_normal{LIVE_SUFFIX}")
        if _preview_rendering():
            if _dirty or image is None:
                self.report({"WARNING"}, "The preview is still updating, try again")
                return {"CANCELLED"}
        else:
            try:
                image = refresh(context)
            except Exception as error:
                traceback.print_exc()
                self.report({"ERROR"}, f"Live bevel failed: {error}")
                return {"CANCELLED"}
        bake_tools._save_image(image, image.name)
        self.report({"INFO"}, f"Saved '{image.name}.tga' to /bakes/")
        return {"FINISHED"}


# ============================================================ #
#                            PANEL                             #
# ============================================================ #

class LIVEBEVEL_PT_Main(Panel):
    bl_label = "Live Bevel (Experimental)"
    bl_idname = "LIVEBEVEL_PT_Main"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "WS Toolkit"

    def draw_header(self, context):
        self.layout.operator("tf2.workflow_help", text="", icon="QUESTION", emboss=False).topic = "LIVE_BEVEL"

    def draw(self, context):
        layout = self.layout
        settings = context.scene.live_bevel

        row = layout.row(align=True)
        row.scale_y = 1.3
        row.operator(LIVEBEVEL_OT_Mark.bl_idname, text="Mark Bevel", icon="MOD_BEVEL").clear = False
        row.operator(LIVEBEVEL_OT_Mark.bl_idname, text="Clear").clear = True
        row.operator(LIVEBEVEL_OT_Select.bl_idname, text="", icon="RESTRICT_SELECT_OFF")
        row.prop(settings, "show_marks", text="", icon="OVERLAY")

        row = layout.row()
        row.scale_y = 1.3
        row.operator(LIVEBEVEL_OT_Toggle.bl_idname, depress=settings.enabled,
                     text="Live Preview", icon="PAUSE" if settings.enabled else "PLAY")
        if settings.error:
            layout.label(text=settings.error, icon="ERROR")

        col = layout.column(align=True)
        col.prop(settings, "radius")
        col.prop(settings, "strength", slider=True)
        col.prop(settings, "cover")
        col.prop(settings, "blend")

        col = layout.column(align=True)
        row = col.row(align=True)
        row.prop(settings, "clean", toggle=True, icon="BRUSH_DATA")
        sub = row.row(align=True)
        sub.enabled = settings.clean
        sub.prop(settings, "clean_size", text="Max")
        row = col.row(align=True)
        row.operator(LIVEBEVEL_OT_Area.bl_idname, text="Clean Area").action = "CLEAN"
        row.operator(LIVEBEVEL_OT_Area.bl_idname, text="Keep Detail").action = "KEEP"
        row.operator(LIVEBEVEL_OT_Area.bl_idname, text="", icon="LOOP_BACK").action = "AUTO"

        if settings.enabled and settings.material:
            main = _main_map(settings.material)
            geo = _cache.get("geo")
            count = len(geo["marks"]) if geo else 0
            col = layout.column(align=True)
            col.scale_y = 0.8
            col.label(text=main.name if main else "No normal map: using a flat one",
                      icon="IMAGE_DATA")
            col.label(text=f"{count} marked edges, {_cache.get('ms', 0.0):.0f} ms per update"
                      if count else "No marked edges yet", icon="INFO")
        row = layout.row()
        row.scale_y = 1.3
        row.operator(LIVEBEVEL_OT_Bake.bl_idname, text="Save to /bakes/", icon="FILE_TICK")


# ============================================================ #
#                       REGISTRATION                           #
# ============================================================ #

classes = (
    LIVEBEVEL_Props,
    LIVEBEVEL_OT_Toggle,
    LIVEBEVEL_OT_Mark,
    LIVEBEVEL_OT_Area,
    LIVEBEVEL_OT_Select,
    LIVEBEVEL_OT_Bake,
    LIVEBEVEL_PT_Main,
)


def register():
    global _draw_handle
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.live_bevel = PointerProperty(type=LIVEBEVEL_Props)
    for name, function in _HANDLERS:
        getattr(bpy.app.handlers, name).append(function)
    if not bpy.app.background:
        _draw_handle = bpy.types.SpaceView3D.draw_handler_add(
            _draw_marked_edges, (), "WINDOW", "POST_VIEW")
    # Pick a running preview up again after the add-on was reloaded.
    request("geometry", "base")


def unregister():
    global _draw_handle
    if bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)
    if _draw_handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_draw_handle, "WINDOW")
        _draw_handle = None
    for name, function in _HANDLERS:
        handlers = getattr(bpy.app.handlers, name)
        if function in handlers:
            handlers.remove(function)
    _cache.clear()
    _shaders.clear()
    if hasattr(bpy.types.Scene, "live_bevel"):
        del bpy.types.Scene.live_bevel
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
