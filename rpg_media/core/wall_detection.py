"""Murs et portes proposés sur une image de carte (CDC « Murs, portes, vision et éclairage », lot 2, MV-2).

Le serveur GPU local (M-LSD, ``POST /walls``) rend des segments bruts, en pixels : murs, mais aussi lignes de la
grille, bords de meubles et lignes fantômes. Ce module garde les portions de segments qui longent un vrai contraste de
l'image floutée (un trait fin de grille s'efface au flou, un mur non), fusionne les segments alignés, devine une porte
dans chaque trou de la taille d'une porte entre deux murs alignés, puis rend des murs au format du codex (fractions de
l'image, origine en haut à gauche). Rien n'est enregistré ici : le créateur corrige puis valide dans le Studio.
"""
from __future__ import annotations

import io
import math

from PIL import Image, ImageFilter

ANALYSIS_SIDE = 2048       # côté le plus long de l'image analysée, en pixels
MAX_PIXELS = 40_000_000    # comme les cartes du codex
MAX_WALLS = 5000           # limite du modèle des murs du codex
STEP = 3.0                 # pas d'échantillonnage le long d'un segment, en pixels d'analyse
CONTRAST = 40              # écart de gris (0-255) de part et d'autre d'un mur, sur l'image floutée
REACH = 6                  # un mur peut être décalé de quelques pixels du segment proposé
ANGLE = math.radians(4)    # segments alignés : même direction à 4° près...
OFFSET = 0.008             # ... et proches (les deux faces d'un mur épais), en fraction du côté le plus long
DIAGONAL = 4               # un mur ni horizontal ni vertical doit être 4 fois plus long que le minimum (débris des angles)
AXIS = math.radians(2)     # à 2° près de l'horizontale ou de la verticale (imprécision de M-LSD) : redressé, si ses
                           # extrémités bougent de 3 fois l'écart entre deux faces d'un mur au plus (vrai mur incliné gardé)
SHADOW = math.radians(20)  # segment presque parallèle à un mur plus long et collé à lui : débris de ce mur
DOOR = (0.01, 0.06)        # trou entre deux murs alignés pris pour une porte, en fraction du côté le plus long


class DetectionError(ValueError):
    pass


def prepare(image: bytes) -> tuple[bytes, int, int]:
    """Image de la carte ramenée à ``ANALYSIS_SIDE`` pixels au plus, en PNG : c'est elle que lit le GPU."""
    try:
        picture = Image.open(io.BytesIO(image))
        if picture.format not in ("PNG", "JPEG", "WEBP") or picture.width * picture.height > MAX_PIXELS:
            raise ValueError
        picture = picture.convert("RGB")
    except Exception:
        raise DetectionError("map_image_invalid") from None
    width, height = picture.size
    scale = min(1.0, ANALYSIS_SIDE / max(width, height))
    if scale < 1.0:
        picture = picture.resize((max(1, round(width * scale)), max(1, round(height * scale))), Image.Resampling.LANCZOS)
    output = io.BytesIO()
    picture.save(output, format="PNG")
    return output.getvalue(), *picture.size


def propose_walls(image: bytes, lines: list) -> dict:
    """``image`` : PNG rendu par ``prepare`` ; ``lines`` : segments ``[x0, y0, x1, y1]`` en pixels de cette image."""
    gray = Image.open(io.BytesIO(image)).convert("L").filter(ImageFilter.GaussianBlur(2))
    w, h = gray.size
    longest = max(w, h)
    pixels = gray.load()
    minimum = max(12.0, 0.01 * longest)

    def value(x, y):
        return pixels[min(w - 1, max(0, int(x))), min(h - 1, max(0, int(y)))]

    supported = []
    for line in lines:
        x0, y0, x1, y1 = (float(v) for v in line)
        supported.extend(_supported_runs(value, x0, y0, x1, y1, minimum))
    walls, doors = _merge(supported, minimum, longest)
    walls.sort(key=_length, reverse=True)
    kept = []
    for wall in walls:
        if not any(_shadowed(wall, longer) for longer in kept):
            kept.append(wall)
    walls = kept
    # Une porte sans mur gardé à l'une de ses extrémités (murs écartés comme débris) n'a plus de sens.
    doors = [door for door in doors if any(math.dist(end, wall_end) <= 2 * REACH for end in (door[:2], door[2:])
                                           for wall in walls for wall_end in (wall[:2], wall[2:]))]
    doors.sort(key=_length, reverse=True)
    doors = doors[:MAX_WALLS // 10]
    walls = walls[:MAX_WALLS - len(doors)]

    def fractions(segment):
        x0, y0, x1, y1 = segment
        return [round(min(1.0, max(0.0, x0 / w)), 4), round(min(1.0, max(0.0, y0 / h)), 4),
                round(min(1.0, max(0.0, x1 / w)), 4), round(min(1.0, max(0.0, y1 / h)), 4)]

    result = []
    for index, segment in enumerate(walls, 1):
        c = fractions(segment)
        if c[:2] != c[2:]:
            result.append({"id": f"ai-w{index}", "kind": "wall", "c": c})
    for index, segment in enumerate(doors, 1):
        c = fractions(segment)
        if c[:2] != c[2:]:
            result.append({"id": f"ai-d{index}", "kind": "door", "c": c, "door": "closed"})
    return {"walls": result, "candidates": len(lines),
            "detected": {"walls": sum(1 for x in result if x["kind"] == "wall"),
                         "doors": sum(1 for x in result if x["kind"] == "door")}}


def _length(segment):
    return math.hypot(segment[2] - segment[0], segment[3] - segment[1])


def _shadowed(segment, longer):
    length = _length(longer)
    dx, dy = (longer[2] - longer[0]) / length, (longer[3] - longer[1]) / length
    difference = abs(math.atan2(segment[3] - segment[1], segment[2] - segment[0]) - math.atan2(dy, dx)) % math.pi
    if min(difference, math.pi - difference) > SHADOW:
        return False
    for x, y in ((segment[0], segment[1]), (segment[2], segment[3])):
        along = (x - longer[0]) * dx + (y - longer[1]) * dy
        if not -3 * REACH <= along <= length + 3 * REACH or abs(-(x - longer[0]) * dy + (y - longer[1]) * dx) > 3 * REACH:
            return False
    return True


def _supported_runs(value, x0, y0, x1, y1, minimum):
    """Portions du segment qui longent un contraste : un segment qui déborde sur une porte ou une salle est coupé."""
    length = math.hypot(x1 - x0, y1 - y0)
    if not math.isfinite(length) or length < minimum:
        return []
    dx, dy = (x1 - x0) / length, (y1 - y0) / length
    nx, ny = -dy, dx
    count = int(length // STEP) + 1
    runs, start, last, misses = [], None, None, 0
    for i in range(count + 1):
        t = min(length, i * STEP)
        px, py = x0 + dx * t, y0 + dy * t
        ok = max(abs(value(px + nx * (o + 2), py + ny * (o + 2)) -
                       value(px + nx * (o - 2), py + ny * (o - 2)))
              for o in range(-REACH, REACH + 1)) >= CONTRAST
        if ok:
            start = t if start is None else start
            last, misses = t, 0
        elif start is not None:
            misses += 1
            if misses > 1:  # un échantillon manqué (tache, texture) ne coupe pas le mur
                if last - start >= minimum:
                    runs.append((start, last))
                start, misses = None, 0
    if start is not None and last - start >= minimum:
        runs.append((start, last))
    return [(x0 + dx * a, y0 + dy * a, x0 + dx * b, y0 + dy * b) for a, b in runs]


def _merge(segments, minimum, longest):
    """Regroupe les segments alignés (direction, décalage), réunit leurs intervalles et cherche les portes."""
    clusters = []  # [angle, offset, total length, [(a, b)]]
    near = max(8.0, OFFSET * longest)
    for segment in sorted(segments, key=_length, reverse=True):
        x0, y0, x1, y1 = segment
        angle = math.atan2(y1 - y0, x1 - x0) % math.pi
        for axis in (0.0, math.pi / 2, math.pi):
            if abs(angle - axis) < AXIS and _length(segment) * math.sin(abs(angle - axis)) <= 3 * near:
                angle = axis % math.pi
        for cluster in clusters:
            difference = abs(angle - cluster[0])
            if min(difference, math.pi - difference) > ANGLE:
                continue
            dx, dy = math.cos(cluster[0]), math.sin(cluster[0])
            offset = -dy * (x0 + x1) / 2 + dx * (y0 + y1) / 2
            # Les deux extrémités, pas seulement le milieu : un long segment un peu incliné ne rejoint pas le groupe.
            if all(abs(-dy * x + dx * y - cluster[1]) <= near for x, y in ((x0, y0), (x1, y1))):
                a, b = sorted((dx * x0 + dy * y0, dx * x1 + dy * y1))
                cluster[1] = (cluster[1] * cluster[2] + offset * (b - a)) / (cluster[2] + b - a)
                cluster[2] += b - a
                cluster[3].append((a, b))
                break
        else:
            dx, dy = math.cos(angle), math.sin(angle)
            a, b = sorted((dx * x0 + dy * y0, dx * x1 + dy * y1))
            offset = -dy * (x0 + x1) / 2 + dx * (y0 + y1) / 2
            clusters.append([angle, offset, b - a, [(a, b)]])
    walls, doors = [], []
    low, high = DOOR[0] * longest, DOOR[1] * longest
    for angle, offset, _, intervals in clusters:
        dx, dy = math.cos(angle), math.sin(angle)

        def point(t):
            return (dx * t - dy * offset, dy * t + dx * offset)

        merged = []
        for a, b in sorted(intervals):
            if merged and a <= merged[-1][1] + STEP:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        shortest = minimum if angle in (0.0, math.pi / 2) else DIAGONAL * minimum
        merged = [m for m in merged if m[1] - m[0] >= shortest]
        for a, b in merged:
            walls.append((*point(a), *point(b)))
        for (_, end), (start, _) in zip(merged, merged[1:]):
            if low <= start - end <= high:
                doors.append((*point(end), *point(start)))
    return walls, doors
