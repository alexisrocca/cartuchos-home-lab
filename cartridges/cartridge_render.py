"""Draws a game as a 3D cartridge (cover as the label) with GSK.

The cartridge is a rounded slab: a front face with grip, label and contacts,
and an edge that follows the rounded outline. The edge is the silhouette of
the slab (convex hull of the outline projected at the front and back depth),
filled as one path, so it stays continuous from any angle.

Everything scales from the cartridge width; positions and angles come from the
caller (carousel, shelf, tiles), so this module knows nothing about layout.
"""

import math
from dataclasses import dataclass
from typing import Optional

from gi.repository import Gdk, GLib, Graphene, Gsk, Gtk

HEIGHT_RATIO = 1.625      # alto / ancho (etiqueta 2:3 + carcasa)
THICKNESS_RATIO = 0.15    # espesor / ancho
LABEL_INSET = 0.075       # margen lateral de la etiqueta / ancho
LABEL_TOP = 0.125         # comienzo de la etiqueta / alto


def rgba(r: float, g: float, b: float, a: float = 1.0) -> Gdk.RGBA:
    color = Gdk.RGBA()
    color.red, color.green, color.blue, color.alpha = r, g, b, a
    return color


# Los init() de Graphene/GSK devuelven un puntero al mismo struct: hay que
# quedarse con el objeto creado, no con lo que devuelve init() (si el temporal
# se libera, el valor queda apuntando a memoria liberada).
def rect(x: float, y: float, w: float, h: float) -> Graphene.Rect:
    value = Graphene.Rect()
    value.init(x, y, w, h)
    return value


def point(x: float, y: float) -> Graphene.Point:
    value = Graphene.Point()
    value.init(x, y)
    return value


def point3d(x: float, y: float, z: float) -> Graphene.Point3D:
    value = Graphene.Point3D()
    value.init(x, y, z)
    return value


def rounded(x: float, y: float, w: float, h: float, radius: float) -> Gsk.RoundedRect:
    value = Gsk.RoundedRect()
    value.init_from_rect(rect(x, y, w, h), radius)
    return value


def rounded_corners(x: float, y: float, w: float, h: float,
                    top_left: float, top_right: float, bottom_right: float, bottom_left: float) -> Gsk.RoundedRect:
    def size(r: float) -> Graphene.Size:
        value = Graphene.Size()
        value.init(r, r)
        return value
    value = Gsk.RoundedRect()
    value.init(rect(x, y, w, h), size(top_left), size(top_right), size(bottom_right), size(bottom_left))
    return value


def stops(*pairs: tuple[float, Gdk.RGBA]) -> list[Gsk.ColorStop]:
    result = []
    for offset, color in pairs:
        stop = Gsk.ColorStop()
        stop.offset, stop.color = offset, color
        result.append(stop)
    return result


@dataclass
class Pose:
    """Where and how a cartridge is drawn, in the coordinates of the widget."""
    origin_x: float          # punto de fuga (centro de la perspectiva)
    origin_y: float
    x: float = 0.0           # desplazamiento desde el origen, en el plano
    y: float = 0.0
    z: float = 0.0           # profundidad (negativo = más lejos)
    width: float = 160.0
    rot_y: float = 0.0       # grados
    rot_x: float = 0.0
    scale: float = 1.0
    dim: float = 0.0         # 0 = normal, 1 = negro
    perspective: float = 1000.0
    shadow: bool = True


def outline(width: float, height: float, radius: float, steps: int = 4) -> list[tuple[float, float]]:
    """Points of a rounded rectangle centered on the origin."""
    w2, h2 = width / 2, height / 2
    corners = ((w2 - radius, -h2 + radius, -90), (w2 - radius, h2 - radius, 0),
               (-w2 + radius, h2 - radius, 90), (-w2 + radius, -h2 + radius, 180))
    points = []
    for cx, cy, start in corners:
        for i in range(steps + 1):
            angle = math.radians(start + 90 * i / steps)
            points.append((cx + radius * math.cos(angle), cy + radius * math.sin(angle)))
    return points


def convex_hull(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    pts = sorted(set(points))
    if len(pts) < 3:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def base_transform(pose: Pose) -> Gsk.Transform:
    transform = Gsk.Transform.new().translate(point(pose.origin_x, pose.origin_y))
    transform = transform.perspective(pose.perspective)
    transform = transform.translate_3d(point3d(pose.x, pose.y, pose.z))
    transform = transform.rotate_3d(pose.rot_y, Graphene.Vec3.y_axis())
    transform = transform.rotate_3d(pose.rot_x, Graphene.Vec3.x_axis())
    return transform.scale(pose.scale, pose.scale)


def project(m: list[float], x: float, y: float, z: float) -> tuple[float, float]:
    """Projects a point with the matrix as 16 floats (row vectors, like
    graphene_matrix_transform_vec4). Plain Python: much cheaper per point."""
    w = x * m[3] + y * m[7] + z * m[11] + m[15] or 1e-6
    return ((x * m[0] + y * m[4] + z * m[8] + m[12]) / w,
            (x * m[1] + y * m[5] + z * m[9] + m[13]) / w)


def draw_cartridge(snapshot: Gtk.Snapshot, pose: Pose, texture: Optional[Gdk.Texture],
                   title: str = "", widget: Optional[Gtk.Widget] = None,
                   oversample: float = 2.0) -> Graphene.Rect:
    """Draws the cartridge and returns its bounding box on screen (for clicks)."""
    width = pose.width
    height = width * HEIGHT_RATIO
    thickness = width * THICKNESS_RATIO
    radius = width * 0.045
    transform = base_transform(pose)
    # Los 16 valores de a uno: to_float() escribe en un búfer que PyGObject
    # reserva más chico y corrompe la memoria.
    graphene_matrix = transform.to_matrix()
    matrix = [graphene_matrix.get_value(row, col) for row in range(4) for col in range(4)]

    # Menos puntos en las esquinas de los cartuchos chicos (no se notan).
    front = outline(width, height, radius, 4 if width >= 90 else 2)
    projected_front = [project(matrix, x, y, thickness / 2) for x, y in front]
    projected_back = [project(matrix, x, y, -thickness / 2) for x, y in front]
    hull = convex_hull(projected_front + projected_back)
    xs = [p[0] for p in hull]
    ys = [p[1] for p in hull]
    bounds = rect(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))

    light = 1.0 - pose.dim

    # Sombra en el piso: una elipse difusa bajo la base del cartucho.
    if pose.shadow and light > 0.05:
        base = [project(matrix, x, height / 2, z) for x in (-width / 2, width / 2) for z in (-thickness / 2, thickness / 2)]
        bx = sum(p[0] for p in base) / 4
        by = max(p[1] for p in base)
        span = max(p[0] for p in base) - min(p[0] for p in base)
        shadow_h = max(8.0, span * 0.2)
        # Degradé radial sin desenfoque: un blur por cartucho y por cuadro era caro.
        snapshot.append_radial_gradient(
            rect(bx - span * 0.7, by - shadow_h * 0.5, span * 1.4, shadow_h),
            point(bx, by), span * 0.62, shadow_h * 0.5, 0, 1,
            stops((0, rgba(0, 0, 0, 0.5 * light)), (0.55, rgba(0, 0, 0, 0.22 * light)), (1, rgba(0, 0, 0, 0))))

    # Canto: la silueta de la pieza, con luz de arriba.
    builder = Gsk.PathBuilder.new()
    builder.move_to(*hull[0])
    for vertex in hull[1:]:
        builder.line_to(*vertex)
    builder.close()
    path = builder.to_path()
    snapshot.push_fill(path, Gsk.FillRule.WINDING)
    snapshot.append_linear_gradient(
        bounds, point(0, bounds.get_y()), point(0, bounds.get_y() + bounds.get_height()),
        stops((0, rgba(.30 * light, .32 * light, .37 * light)), (0.55, rgba(.16 * light, .17 * light, .20 * light)),
              (1, rgba(.10 * light, .11 * light, .13 * light))))
    snapshot.pop()

    # Luz: cada tramo del canto (el contorno redondeado, de a segmentos) se
    # ilumina según hacia dónde mira en 3D, con una luz arriba a la izquierda:
    # difusa más un brillo especular. Todo en 2D sobre lo ya proyectado.
    rotation = rotation_of(pose)
    draw_side_faces(snapshot, front, projected_front, projected_back, rotation, light,
                    width * pose.scale / 3.5)

    # Frente: se dibuja plano en una textura (una vez por juego) y en
    # perspectiva solo se pone esa textura. Recortes y sombras bajo una
    # transformación 3D dejaban costuras horizontales en la GPU.
    front_texture = FRONTS.get(widget, texture, title, width, oversample) if widget is not None else None
    snapshot.save()
    # El frente es un rectángulo plano: en vez de la transformación 3D se usa
    # la homografía equivalente, que lleva el plano z=0 del cartucho al z=0 de
    # la pantalla. Se ve igual, pero GSK, que en un repintado parcial invierte
    # la transformación sobre puntos de pantalla con z=0 para saber qué parte
    # dibujar, con la 3D caía fuera del plano y recortaba mal (las rayas
    # abajo en los cartuchos de los costados al mover el mouse).
    corners = [(-width / 2, -height / 2), (width / 2, -height / 2), (width / 2, height / 2), (-width / 2, height / 2)]
    screen = [project(matrix, x, y, thickness / 2) for x, y in corners]
    snapshot.transform(homography(corners, screen))
    if front_texture is not None:
        snapshot.append_texture(front_texture, rect(-width / 2, -height / 2, width, height))
        if pose.dim < 0.3:                 # en los oscurecidos no se ve
            append_front_light(snapshot, width, height, rotation)
    else:
        snapshot.translate(point(-width / 2, -height / 2))
        draw_front(snapshot, width, height, texture, title)
    snapshot.restore()
    if pose.dim > 0.001:
        # Oscurecer = la silueta del frente (ya proyectada) en un color oscuro
        # semitransparente encima: el mismo color que una matriz de color,
        # sin imágenes intermedias (que en repintados parciales se corrían).
        builder = Gsk.PathBuilder.new()
        builder.move_to(*projected_front[0])
        for vertex in projected_front[1:]:
            builder.line_to(*vertex)
        builder.close()
        snapshot.append_fill(builder.to_path(), Gsk.FillRule.WINDING, rgba(.024, .03, .05, min(1.0, pose.dim)))
    return bounds


LIGHT = (-0.42, -0.78, 0.47)           # hacia la luz: arriba a la izquierda y adelante
_norm = math.sqrt(sum(c * c for c in LIGHT))
LIGHT = tuple(c / _norm for c in LIGHT)
_half = (LIGHT[0], LIGHT[1], LIGHT[2] + 1)
_norm = math.sqrt(sum(c * c for c in _half))
HALF = tuple(c / _norm for c in _half)  # entre la luz y la vista, para el especular


def rotation_of(pose: Pose) -> list[list[float]]:
    """3x3 rotation of the cartridge (rot_x, then rot_y, as GSK applies
    them; row vectors), for normals. Computed here: going through
    Gsk.Transform cost more than the rest of the lighting."""
    a, b = math.radians(pose.rot_y), math.radians(pose.rot_x)
    ca, sa, cb, sb = math.cos(a), math.sin(a), math.cos(b), math.sin(b)
    return [[ca, 0.0, -sa],
            [sb * sa, cb, sb * ca],
            [cb * sa, -sb, cb * ca]]


def rotate(r: list[list[float]], x: float, y: float, z: float) -> tuple[float, float, float]:
    return (x * r[0][0] + y * r[1][0] + z * r[2][0],
            x * r[0][1] + y * r[1][1] + z * r[2][1],
            x * r[0][2] + y * r[1][2] + z * r[2][2])


def polygon(points: list) -> Gsk.Path:
    builder = Gsk.PathBuilder.new()
    builder.move_to(*points[0])
    for vertex in points[1:]:
        builder.line_to(*vertex)
    builder.close()
    return builder.to_path()


SIDES = ((0, -1), (1, 0), (0, 1), (-1, 0))    # arriba, derecha, abajo, izquierda


def side_spans(count: int) -> list[tuple[int, int]]:
    """For an outline of `count` points (four corners of equal steps,
    starting at the top right one), the point range of each side, from the
    middle of one corner to the middle of the next."""
    per = count // 4
    mid = per // 2
    # Esquinas: 0 arriba-derecha, 1 abajo-derecha, 2 abajo-izquierda, 3 arriba-izquierda.
    starts = [3 * per + mid, mid, per + mid, 2 * per + mid]   # arriba, derecha, abajo, izquierda
    return [(start, start + per) for start in starts]


def side_shade(rotation: list, nx: float, ny: float) -> float:
    wx, wy, wz = rotate(rotation, nx, ny, 0)
    diffuse = max(0.0, wx * LIGHT[0] + wy * LIGHT[1] + wz * LIGHT[2])
    # Plástico mate: brillo especular ancho y suave, nada de reflejo de vidrio.
    spec = max(0.0, wx * HALF[0] + wy * HALF[1] + wz * HALF[2]) ** 3
    return 0.09 + 0.48 * diffuse + 0.22 * spec


def draw_side_faces(snapshot: Gtk.Snapshot, front: list, projected_front: list, projected_back: list,
                    rotation: list, light: float, grain_tile: float) -> None:
    """The visible sides of the edge, each one a single shape (with its
    corners) shaded by where it faces in 3D: diffuse plus specular. A side
    counts as visible when, on screen, its back edge sticks out past the
    front one by about a pixel (with perspective, the angle alone lies)."""
    count = len(front)
    for (nx, ny), (start, end) in zip(SIDES, side_spans(count)):
        fs, fe = projected_front[start % count], projected_front[end % count]
        bs, be = projected_back[start % count], projected_back[end % count]
        dx, dy = fe[0] - fs[0], fe[1] - fs[1]
        length = math.hypot(dx, dy) or 1.0
        out = ((bs[0] + be[0] - fs[0] - fe[0]) * dy - (bs[1] + be[1] - fs[1] - fe[1]) * dx) / (2 * length)
        if out < 0.8:
            continue
        idx = [i % count for i in range(start, end + 1)]
        points = [projected_front[i] for i in idx] + [projected_back[i] for i in reversed(idx)]
        v = side_shade(rotation, nx, ny) * light
        # El mismo grano mate que el frente, anclado al cartucho para que se
        # mueva con él (no que "nade" por encima al pasar de juego).
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        area = rect(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
        ax, ay = projected_front[0]
        snapshot.push_fill(polygon(points), Gsk.FillRule.WINDING)
        snapshot.append_color(rgba(v * .94, v * .97, v * 1.08), area)
        snapshot.push_repeat(area, rect(ax, ay, grain_tile, grain_tile))
        snapshot.append_texture(grain_texture(), rect(ax, ay, grain_tile, grain_tile))
        snapshot.pop()
        snapshot.pop()


def append_front_light(snapshot: Gtk.Snapshot, width: float, height: float, rotation: list) -> None:
    """In the front's own plane (under its homography, with the texture):
    a thin bevel lit on the sides facing the light and dark on the others,
    and a sheen that slides as the cartridge turns. No paths: cheap."""
    if width < 70:
        return                             # en los chicos (el estante) no se nota
    colors = []
    for nx, ny in SIDES:
        wx, wy, wz = rotate(rotation, nx * 0.7, ny * 0.7, 0.7)
        d = wx * LIGHT[0] + wy * LIGHT[1] + wz * LIGHT[2]
        colors.append(rgba(1, 1, 1, min(.32, (d - .45) * 1.0)) if d > .45 else rgba(0, 0, 0, min(.4, (.45 - d) * 1.0)))
    bevel = max(1.0, width * 0.007)
    radius = width * 0.045
    body = rounded(-width / 2, -height / 2, width, height, radius)
    # Brillo de plástico mate: una luz ancha y muy suave que se corre al girar
    # el cartucho, en todo el frente (recortada a sus esquinas redondeadas).
    fx, fy, fz = rotate(rotation, 0, 0, 1)
    center = 0.3 - fx * 1.4 - fy * 1.0
    glow = 0.075 * (0.6 + 0.4 * max(0.0, fx * LIGHT[0] + fy * LIGHT[1] + fz * LIGHT[2]))
    clamp = lambda t: max(0.0, min(1.0, t))
    snapshot.push_rounded_clip(body)
    snapshot.append_linear_gradient(
        rect(-width / 2, -height / 2, width, height),
        point(-width / 2, -height / 2), point(width / 2, height / 2),
        stops((0, rgba(1, 1, 1, glow * clamp(1 - abs(center) / 0.55))),
              (clamp(center), rgba(1, 1, 1, glow)),
              (1, rgba(1, 1, 1, glow * clamp(1 - abs(1 - center) / 0.55)))))
    snapshot.pop()
    snapshot.append_border(body, [bevel] * 4, colors)


def homography(source: list, target: list) -> Gsk.Transform:
    """Transform that maps four points of the z=0 plane onto four others
    (also on z=0), as a 4x4 matrix that leaves z alone."""
    rows, values = [], []
    for (x, y), (u, v) in zip(source, target):
        rows.append([x, y, 1, 0, 0, 0, -u * x, -u * y]); values.append(u)
        rows.append([0, 0, 0, x, y, 1, -v * x, -v * y]); values.append(v)
    a, b, c, d, e, f, g, h = solve(rows, values)
    matrix = Graphene.Matrix()
    matrix.init_from_float([a, d, 0, g,
                            b, e, 0, h,
                            0, 0, 1, 0,
                            c, f, 0, 1])
    return Gsk.Transform.new().matrix(matrix)


def solve(rows: list, values: list) -> list:
    """Gaussian elimination with partial pivoting (8x8 here)."""
    n = len(values)
    m = [row[:] + [value] for row, value in zip(rows, values)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
        m[col], m[pivot] = m[pivot], m[col]
        lead = m[col][col]
        for r in range(col + 1, n):
            factor = m[r][col] / lead
            if factor:
                for k in range(col, n + 1):
                    m[r][k] -= factor * m[col][k]
    result = [0.0] * n
    for r in range(n - 1, -1, -1):
        result[r] = (m[r][n] - sum(m[r][k] * result[k] for k in range(r + 1, n))) / m[r][r]
    return result


_GRAIN: list = []


def grain_texture() -> Gdk.Texture:
    """Speckles of light and shade, almost transparent, that tile seamlessly:
    the matte texture of the plastic. Made once."""
    if not _GRAIN:
        import random  # pylint: disable=import-outside-toplevel
        rng = random.Random(7)
        size = 96
        data = bytearray()
        for _ in range(size * size):
            value = rng.random()
            if value < 0.5:                # oscuro
                alpha = int((0.5 - value) * 2 * 40)
                data += bytes((0, 0, 0, alpha))
            else:                          # claro
                alpha = int((value - 0.5) * 2 * 22)
                data += bytes((alpha, alpha, alpha, alpha))   # premultiplicado
        _GRAIN.append(Gdk.MemoryTexture.new(size, size, Gdk.MemoryFormat.R8G8B8A8_PREMULTIPLIED,
                                            GLib.Bytes.new(bytes(data)), size * 4))
    return _GRAIN[0]


def draw_front(snapshot: Gtk.Snapshot, width: float, height: float,
               texture: Optional[Gdk.Texture], title: str) -> None:
    """The front face, flat, from (0, 0) to (width, height)."""
    radius = width * 0.045
    body = rounded(0, 0, width, height, radius)
    snapshot.push_rounded_clip(body)
    snapshot.append_linear_gradient(
        rect(0, 0, width, height), point(0, 0), point(width * .4, height),
        stops((0, rgba(.28, .30, .35)), (0.4, rgba(.17, .18, .21)), (1, rgba(.11, .12, .15))))
    # Grano del plástico (texturado mate), con un tamaño de grano proporcional
    # al cartucho para que se vea igual a cualquier escala.
    tile = width / 3.5
    snapshot.push_repeat(rect(0, 0, width, height), rect(0, 0, tile, tile))
    snapshot.append_texture(grain_texture(), rect(0, 0, tile, tile))
    snapshot.pop()
    # Agarre estriado.
    grip_y, grip_h = height * 0.03, height * 0.065
    step = max(2.0, width * 0.034)
    gx = width * 0.16
    while gx < width * 0.84:
        snapshot.append_color(rgba(0, 0, 0, .45), rect(gx, grip_y, step * 0.25, grip_h))
        snapshot.append_color(rgba(1, 1, 1, .13), rect(gx + step * 0.25, grip_y, step * 0.25, grip_h))
        gx += step
    # Etiqueta (la carátula), hundida en la carcasa.
    lx, ly = width * LABEL_INSET, height * LABEL_TOP
    lw = width * (1 - 2 * LABEL_INSET)
    lh = lw * 1.5
    label = rounded(lx, ly, lw, lh, max(1.5, width * 0.018))
    snapshot.append_outset_shadow(label, rgba(1, 1, 1, .10), 0, -1, 0, 0)
    snapshot.push_rounded_clip(label)
    if texture is not None:
        snapshot.append_scaled_texture(texture, Gsk.ScalingFilter.TRILINEAR, cover_rect(texture, lx, ly, lw, lh))
    else:
        snapshot.append_color(rgba(.20, .23, .30), rect(lx, ly, lw, lh))
        if title:
            draw_placeholder_title(snapshot, title, lx, ly, lw, lh)
    snapshot.append_inset_shadow(label, rgba(0, 0, 0, .5), 0, 2, 0, 3)
    snapshot.pop()
    # Contactos: dedos dorados de borde de placa, con la punta redondeada,
    # brillo metálico de costado a costado y una sombra corta que los apoya
    # sobre el plástico. Sin ranura ni marco: pocos dedos y anchos para que
    # se lean igual al achicarse el cartucho.
    pins, row_w = 12, width * 0.56
    pitch = row_w / pins
    pin_w, pin_h = pitch * 0.62, height * 0.046
    pins_x, pins_y = (width - row_w) / 2, height * 0.93
    tip = pin_w * 0.42
    for i in range(pins):
        px = pins_x + i * pitch + (pitch - pin_w) / 2
        finger = rounded_corners(px, pins_y, pin_w, pin_h, tip, tip, pin_w * 0.12, pin_w * 0.12)
        snapshot.append_outset_shadow(finger, rgba(0, 0, 0, .45), 0, pin_h * 0.05, 0, pin_h * 0.07)
        snapshot.push_rounded_clip(finger)
        snapshot.append_linear_gradient(
            rect(px, pins_y, pin_w, pin_h), point(px, 0), point(px + pin_w, 0),
            stops((0, rgba(.60, .44, .19, 1)), (0.3, rgba(.97, .85, .54, 1)), (0.55, rgba(.88, .72, .38, 1)),
                  (1, rgba(.56, .40, .17, 1))))
        snapshot.append_linear_gradient(
            rect(px, pins_y, pin_w, pin_h), point(0, pins_y), point(0, pins_y + pin_h),
            stops((0, rgba(1, 1, 1, .38)), (0.22, rgba(1, 1, 1, 0)), (0.7, rgba(0, 0, 0, 0)), (1, rgba(0, 0, 0, .28))))
        snapshot.pop()
    # Brillo del plástico y borde.
    snapshot.append_linear_gradient(
        rect(0, 0, width, height), point(0, 0), point(width, height * .55),
        stops((0, rgba(1, 1, 1, .08)), (0.45, rgba(1, 1, 1, .02)), (0.7, rgba(1, 1, 1, 0)), (1, rgba(1, 1, 1, 0))))
    snapshot.append_inset_shadow(body, rgba(1, 1, 1, .10), 0, 1, 0, 0)
    snapshot.pop()


class FrontCache:
    """One rendered front face per cover, reused at every size.

    The card changes size all the time (focus, parallax, transitions); keying
    the cache by size made it miss on almost every change and draw one frame
    without it, which showed as a jump in sharpness. Now each cover has a
    single texture, rendered at the largest size it has been asked for
    (rounded up in steps), and the GPU scales it down with mipmaps.

    Rendering is never done while a frame is being built (the renderer is not
    reentrant there and crashes): a missing or too small front is requested
    and rendered right after, from an idle callback; meanwhile the previous
    one keeps being used."""

    LIMIT = 64
    STEP = 128

    def __init__(self) -> None:
        self.items: dict[object, tuple[int, Gdk.Texture]] = {}
        self.pending: dict[object, tuple] = {}

    @classmethod
    def pixels_for(cls, width: float, oversample: float) -> int:
        return max(cls.STEP, -(-int(width * oversample) // cls.STEP) * cls.STEP)

    def get(self, widget: Gtk.Widget, texture: Optional[Gdk.Texture], title: str,
            width: float, oversample: float) -> Optional[Gdk.Texture]:
        subject = texture if texture is not None else title
        cached = self.items.get(subject)
        needed = self.pixels_for(width, oversample)
        if cached is not None and cached[0] >= needed:
            return cached[1]
        queued = self.pending.get(subject)
        if queued is None or queued[0] < needed:
            if not self.pending:
                GLib.idle_add(self._render_pending)
            self.pending[subject] = (needed, widget, texture, title)
        return cached[1] if cached is not None else None

    def _render_pending(self) -> bool:
        pending, self.pending = self.pending, {}
        redraw = set()
        for subject, (pixels, widget, texture, title) in pending.items():
            native = widget.get_native()
            if native is None:
                continue
            # Drawn directly at its size in pixels, never small and scaled up:
            # GSK picks the cover's mipmap from the untransformed size, and
            # scaling afterwards left it blocky.
            snap = Gtk.Snapshot()
            draw_front(snap, float(pixels), pixels * HEIGHT_RATIO, texture, title)
            node = snap.to_node()
            if node is None:
                continue
            front = native.get_renderer().render_texture(node, rect(0, 0, pixels, pixels * HEIGHT_RATIO))
            if subject not in self.items and len(self.items) >= self.LIMIT:
                self.items.pop(next(iter(self.items)))
            self.items[subject] = (pixels, front)
            redraw.add(widget)
        for widget in redraw:
            widget.queue_draw()
        return False


FRONTS = FrontCache()


def cover_rect(texture: Gdk.Texture, x: float, y: float, w: float, h: float) -> Graphene.Rect:
    """Rect that covers (x, y, w, h) keeping the texture's aspect ratio."""
    tw, th = texture.get_width(), texture.get_height()
    scale = max(w / tw, h / th)
    sw, sh = tw * scale, th * scale
    return rect(x + (w - sw) / 2, y + (h - sh) / 2, sw, sh)


def draw_placeholder_title(snapshot: Gtk.Snapshot, title: str, x: float, y: float, w: float, h: float) -> None:
    from gi.repository import Pango  # pylint: disable=import-outside-toplevel
    layout = Pango.Layout.new(Gtk.Label().get_pango_context())
    layout.set_text(title, -1)
    layout.set_width(int((w - 8) * Pango.SCALE))
    layout.set_alignment(Pango.Alignment.CENTER)
    layout.set_wrap(Pango.WrapMode.WORD_CHAR)
    font = Pango.FontDescription.from_string(f"Sans Bold {max(6, int(w / 9))}")
    layout.set_font_description(font)
    _ink, logical = layout.get_pixel_extents()
    snapshot.save()
    snapshot.translate(point(x + 4, y + (h - logical.height) / 2))
    snapshot.append_layout(layout, rgba(1, 1, 1, .9))
    snapshot.restore()
