# """
# cap_sku_mapper.py  (v2 – full edge-case edition)
# =================================================
# Python-side CAP → SKU brand-and-package-type mapper.

# Edge cases handled
# ------------------
# 1. Duplicate cap detections (IoU >= 0.5)  -> deduped BEFORE mapping; highest-
#    confidence detection kept (falls back to largest area when conf unavailable).
# 2. Duplicate SKU detections (IoU >= 0.5)  -> deduped the same way.
# 3. Distance threshold (MAX_MATCH_DIST)    -> P2 / P3 respect a per-phase pixel
#    limit so a brand match 800 px away does not beat a nearby unknown.
# 4. One-slot-per-SKU assignment            -> once a cap claims an SKU slot, the
#    next cap of the same brand picks the *next* nearest unoccupied SKU.
# 5. "Other Caps" / brand=""                -> straight to P4 (NULL), no random
#    assignment.
# 6. Image with only caps / only SKUs       -> handled gracefully (P4 for caps).
# 7. Front-facing cap + body both detected  -> correct by design: cap maps to the
#    body (SKU) that sits directly beneath it (different class_ids, never deduped).

# Phase summary
# -------------
# P1  Vertical overlap  + same brand + same pkg type  (unlimited distance)
# P2  Nearest           + same brand + same pkg type  (<= MAX_MATCH_DIST_P2 px)
# P3  Nearest           + same brand  (any pkg type)  (<= MAX_MATCH_DIST_P3 px)
# P4  Synthetic fallback -> prod_class_id = -1, logged
# """

# from __future__ import annotations

# import logging
# import math
# from collections import defaultdict

# logger = logging.getLogger(__name__)

# # ── Tuneable thresholds ───────────────────────────────────────────────────────
# MAX_MATCH_DIST_P2: float = 500.0   # pixels – P2 brand+pkg nearest
# MAX_MATCH_DIST_P3: float = 350.0   # pixels – P3 brand-only fallback
# IOU_DEDUP_THRESHOLD: float = 0.50  # IoU above which two boxes are duplicates

# # ── Brand normalisation ───────────────────────────────────────────────────────
# _BRAND_TOKENS: dict[str, str] = {
#     "coke":      "coca-cola", "coca-cola": "coca-cola",
#     "coca":      "coca-cola", "cola":      "coca-cola",
#     "sprite":    "sprite",
#     "fanta":     "fanta",
#     "kinley":    "kinley",
#     "thums":     "thums up",  "thumbs":   "thums up",
#     "thumsup":   "thums up",
#     "limca":     "limca",
#     "maaza":     "maaza",
#     "pepsi":     "pepsi",
#     "mirinda":   "mirinda",
#     "7up":       "7up",       "7-up":     "7up",
#     "slice":     "slice",
#     "sting":     "sting",
#     "aquafina":  "aquafina",
# }


# def extract_brand(name: str) -> str:
#     """Return canonical brand key, or '' for unrecognised names."""
#     tokens = name.lower().replace("-", " ").split()
#     for tok in tokens:
#         if tok in _BRAND_TOKENS:
#             return _BRAND_TOKENS[tok]
#     return ""


# # ── Package-type normalisation ────────────────────────────────────────────────
# def extract_package_type(name: str) -> str:
#     """Return: 'glass' | 'pet' | 'can' | 'soda' | 'water' | ''"""
#     n = name.lower()
#     if "glass" in n:
#         return "glass"
#     if "pet" in n or "bottle" in n:
#         return "pet"
#     if "can" in n:
#         return "can"
#     if "soda" in n:
#         return "soda"
#     if "water" in n:
#         return "water"
#     for colour in ("red", "blue", "orange", "green", "black"):
#         if colour in n and "cap" in n:
#             return "pet"
#     return ""


# # ── Geometry helpers ──────────────────────────────────────────────────────────
# def _centroid(r: dict) -> tuple:
#     return ((r["x1"] + r["x2"]) / 2.0, (r["y1"] + r["y2"]) / 2.0)


# def _dist(a: dict, b: dict) -> float:
#     ax, ay = _centroid(a)
#     bx, by = _centroid(b)
#     return math.hypot(ax - bx, ay - by)


# def _area(r: dict) -> float:
#     return max(0.0, r["x2"] - r["x1"]) * max(0.0, r["y2"] - r["y1"])


# def _iou(a: dict, b: dict) -> float:
#     ix1 = max(a["x1"], b["x1"])
#     iy1 = max(a["y1"], b["y1"])
#     ix2 = min(a["x2"], b["x2"])
#     iy2 = min(a["y2"], b["y2"])
#     inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
#     if inter == 0.0:
#         return 0.0
#     union = _area(a) + _area(b) - inter
#     return inter / union if union > 0 else 0.0


# def _x_overlap(cap: dict, sku: dict) -> bool:
#     cx = (cap["x1"] + cap["x2"]) / 2.0
#     return sku["x1"] <= cx <= sku["x2"]


# # ── IoU-based deduplication ───────────────────────────────────────────────────
# def _dedup_by_iou(records: list, class_key: str) -> list:
#     """
#     Remove duplicate detections (IoU >= IOU_DEDUP_THRESHOLD) within the same
#     (store_id, image_file_name, iteration_id, class_id) group.

#     Keeps highest-confidence detection; falls back to largest area.

#     NOTE: front-facing bottles have DIFFERENT class_ids for cap vs body, so
#     they are never compared and both are always kept.
#     """
#     if not records:
#         return records

#     groups = defaultdict(list)
#     for r in records:
#         key = (r["store_id"], r["image_file_name"], r["iteration_id"], r[class_key])
#         groups[key].append(r)

#     kept = []
#     total_removed = 0

#     for key, group in groups.items():
#         def _sort_key(r):
#             conf = r.get("confidence", 0.0) or 0.0
#             return (-conf, -_area(r))

#         group_sorted = sorted(group, key=_sort_key)
#         accepted = []

#         for candidate in group_sorted:
#             is_dup = any(_iou(candidate, keeper) >= IOU_DEDUP_THRESHOLD
#                          for keeper in accepted)
#             if not is_dup:
#                 accepted.append(candidate)
#             else:
#                 total_removed += 1

#         kept.extend(accepted)

#     if total_removed:
#         logger.info(
#             f"IoU dedup removed {total_removed} duplicate(s) "
#             f"(iou_threshold={IOU_DEDUP_THRESHOLD})"
#         )
#     return kept


# # ── Core mapping ──────────────────────────────────────────────────────────────
# def map_caps_to_skus(
#     cap_records: list,
#     sku_records: list,
#     cap_class_names: dict,
#     sku_class_names: dict,
# ) -> list:
#     """
#     For every cap record, find the best-matching SKU prod_class_id.

#     Returns the (deduped) cap list with 'prod_class_id' and
#     'prod_class_name' added to each dict.
#     """

#     # Step 0: IoU dedup
#     before_cap, before_sku = len(cap_records), len(sku_records)
#     cap_records = _dedup_by_iou(cap_records, "cap_class_id")
#     sku_records  = _dedup_by_iou(sku_records,  "prod_class_id")
#     logger.info(
#         f"After IoU dedup — caps: {before_cap}→{len(cap_records)}, "
#         f"SKUs: {before_sku}→{len(sku_records)}"
#     )

#     # Annotate brand/pkg
#     for c in cap_records:
#         name = cap_class_names.get(c["cap_class_id"], "")
#         c["_brand"]   = extract_brand(name)
#         c["_pkg"]     = extract_package_type(name)
#         c["_capname"] = name

#     for s in sku_records:
#         name = sku_class_names.get(s["prod_class_id"], "")
#         s["_brand"] = extract_brand(name)
#         s["_pkg"]   = extract_package_type(name)
#         s["_name"]  = name

#     # Index SKUs by image
#     sku_index = defaultdict(list)
#     for s in sku_records:
#         key = (s["store_id"], s["image_file_name"], s["iteration_id"])
#         sku_index[key].append(s)

#     # Per-image occupied slots (prevents two caps claiming the same SKU instance)
#     occupied: dict = defaultdict(set)

#     stats = {"p1": 0, "p2": 0, "p3": 0, "p4": 0,
#              "p2_od": 0, "p3_od": 0}

#     for cap in cap_records:
#         key      = (cap["store_id"], cap["image_file_name"], cap["iteration_id"])
#         all_skus = sku_index.get(key, [])
#         used     = occupied[key]
#         brand    = cap["_brand"]
#         pkg      = cap["_pkg"]

#         def free(skus):
#             return [s for s in skus if id(s) not in used]

#         # P1: vertical overlap + brand + pkg
#         p1 = free([
#             s for s in all_skus
#             if s["_brand"] == brand
#             and (pkg == "" or s["_pkg"] == "" or s["_pkg"] == pkg)
#             and _x_overlap(cap, s)
#         ])
#         if p1:
#             best = min(p1, key=lambda s: _dist(cap, s))
#             cap["prod_class_id"]   = best["prod_class_id"]
#             cap["prod_class_name"] = best["_name"]
#             used.add(id(best))
#             stats["p1"] += 1
#             logger.debug(f"[P1] {cap['_capname']} → {best['_name']} dist={_dist(cap,best):.0f}px")
#             continue

#         # P2: nearest brand+pkg within distance limit
#         p2_all = free([
#             s for s in all_skus
#             if s["_brand"] == brand
#             and (pkg == "" or s["_pkg"] == "" or s["_pkg"] == pkg)
#         ])
#         p2 = [s for s in p2_all if _dist(cap, s) <= MAX_MATCH_DIST_P2]
#         if p2:
#             best = min(p2, key=lambda s: _dist(cap, s))
#             cap["prod_class_id"]   = best["prod_class_id"]
#             cap["prod_class_name"] = best["_name"]
#             used.add(id(best))
#             stats["p2"] += 1
#             logger.debug(f"[P2] {cap['_capname']} → {best['_name']} dist={_dist(cap,best):.0f}px")
#             continue
#         elif p2_all:
#             stats["p2_od"] += 1
#             nd = min(_dist(cap, s) for s in p2_all)
#             logger.warning(
#                 f"[P2-over-dist] {cap['_capname']} brand={brand} pkg={pkg}: "
#                 f"nearest same-brand+pkg SKU={nd:.0f}px > limit={MAX_MATCH_DIST_P2}px → P3"
#             )

#         # P3: brand-only within distance limit
#         p3_all = free([s for s in all_skus if s["_brand"] == brand])
#         p3 = [s for s in p3_all if _dist(cap, s) <= MAX_MATCH_DIST_P3]
#         if p3:
#             best = min(p3, key=lambda s: _dist(cap, s))
#             cap["prod_class_id"]   = best["prod_class_id"]
#             cap["prod_class_name"] = best["_name"]
#             used.add(id(best))
#             stats["p3"] += 1
#             logger.warning(
#                 f"[P3-brand-only] {cap['_capname']} → {best['_name']} "
#                 f"(pkg mismatch OK; dist={_dist(cap,best):.0f}px)"
#             )
#             continue
#         elif p3_all:
#             stats["p3_od"] += 1
#             nd = min(_dist(cap, s) for s in p3_all)
#             logger.warning(
#                 f"[P3-over-dist] {cap['_capname']} brand={brand}: "
#                 f"nearest same-brand SKU={nd:.0f}px > limit={MAX_MATCH_DIST_P3}px → P4"
#             )

#         # P4: synthetic fallback
#         synthetic = f"{brand} {pkg}".strip() if brand else cap["_capname"]
#         cap["prod_class_id"]   = -1
#         cap["prod_class_name"] = synthetic
#         stats["p4"] += 1
#         logger.warning(
#             f"[P4-synthetic] {cap['_capname']} → '{synthetic}' "
#             f"(no SKU match; brand='{brand}')"
#         )

#     logger.info(
#         f"cap_sku_mapper v2 | caps={len(cap_records)} | "
#         f"P1={stats['p1']} P2={stats['p2']}(od={stats['p2_od']}) "
#         f"P3={stats['p3']}(od={stats['p3_od']}) P4={stats['p4']}"
#     )
#     return cap_records


# # ── DB insertion ──────────────────────────────────────────────────────────────
# def insert_mapped_cap_records(cur, cap_records: list, conn=None, chunk_size: int = 50) -> int:
#     """Insert mapped caps into temp.cap_prediction_temp. P4 records → NULL prod_class_id."""
#     insert_sql = """
#         INSERT INTO temp.cap_prediction_temp (
#             store_id, image_file_name, s3path_annotated_file,
#             iteration_id, cap_class_id, prod_class_id,
#             x1, x2, y1, y2, shelfnumber, brand_name
#         ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
#         ON CONFLICT DO NOTHING
#     """
#     rows = [
#         (
#             r["store_id"], r["image_file_name"], r.get("s3path_annotated_file", ""),
#             r["iteration_id"], r["cap_class_id"],
#             r["prod_class_id"] if r["prod_class_id"] != -1 else None,
#             r["x1"], r["x2"], r["y1"], r["y2"],
#             r.get("shelfnumber", 0), r.get("_brand", ""),
#         )
#         for r in cap_records
#     ]
#     inserted = 0
#     for i in range(0, len(rows), chunk_size):
#         chunk = rows[i: i + chunk_size]
#         try:
#             cur.executemany(insert_sql, chunk)
#             if conn:
#                 conn.commit()
#             inserted += len(chunk)
#         except Exception as e:
#             logger.error(f"Failed inserting cap chunk {i}–{i+len(chunk)}: {e}")
#             raise
#     logger.info(f"Total cap rows inserted: {inserted}")
#     return inserted


# # ── Tuple ↔ dict helpers ──────────────────────────────────────────────────────
# CAP_TUPLE_FIELDS = [
#     "store_id", "image_file_name", "iteration_id",
#     "cap_class_id", "x1", "x2", "y1", "y2",
#     "prod_class_id", "shelfnumber", "s3path_annotated_file",
# ]
# SKU_TUPLE_FIELDS = [
#     "store_id", "image_file_name", "iteration_id",
#     "prod_class_id", "x1", "x2", "y1", "y2",
#     "shelfnumber", "brand_name", "s3path_annotated_file",
# ]


# def cap_tuples_to_dicts(tuples: list) -> list:
#     return [dict(zip(CAP_TUPLE_FIELDS, t)) for t in tuples]


# def sku_tuples_to_dicts(tuples: list) -> list:
#     return [dict(zip(SKU_TUPLE_FIELDS, t)) for t in tuples]


"""
cap_sku_mapper.py  (v3 – controlled-reuse edition)
===================================================
Python-side CAP → SKU brand-and-package-type mapper.

Key change from v2
------------------
"One-slot-per-SKU" is now SOFT, not hard.

Real-world scenario this fixes:
    Image has 1 visible Coca-Cola bottle + 3 Coca-Cola caps
    (back-row bottles partially hidden / only caps visible).

    v2 behaviour  → cap 1 claims the bottle, caps 2 & 3 fall to P4 (synthetic).
    v3 behaviour  → cap 1 claims the bottle first; caps 2 & 3, finding no FREE
                    same-brand SKU, are allowed to REUSE the nearest already-
                    claimed SKU rather than getting a wrong P4 label.

    Reuse is only permitted as a last resort — free slots are always preferred.
    Brand and distance guards are still enforced during reuse, so a Pepsi cap
    can never fall back onto a Coke bottle.

Edge cases handled
------------------
1.  Duplicate cap detections  (IoU >= IOU_DEDUP_THRESHOLD)
        → deduped BEFORE mapping; highest-confidence kept (area as tie-break).
2.  Duplicate SKU detections  (IoU >= IOU_DEDUP_THRESHOLD)
        → deduped the same way.
3.  Distance thresholds
        → P2 / P3 respect per-phase pixel limits.
        → Reuse (P2-reuse / P3-reuse) uses the same limits.
4.  Caps > visible SKUs (the primary new case)
        → controlled reuse: extra caps map to nearest already-claimed SKU
          of the same brand, still within distance limits.
5.  "Other Caps" / brand=""
        → straight to P4 (NULL), no random assignment.
6.  Image with only caps / only SKUs
        → handled gracefully (P4 for all caps).
7.  Front-facing cap + body both detected
        → correct by design: different class_ids, never deduped against each other.

Phase summary
-------------
P1        Vertical x-overlap + same brand + compatible pkg  (no distance limit)
P2        Nearest free SKU   + same brand + compatible pkg  (<= MAX_MATCH_DIST_P2)
P2-reuse  Nearest used SKU   + same brand + compatible pkg  (<= MAX_MATCH_DIST_P2)
          (only when zero free same-brand+pkg SKUs exist in image)
P3        Nearest free SKU   + same brand  (any pkg)        (<= MAX_MATCH_DIST_P3)
P3-reuse  Nearest used SKU   + same brand  (any pkg)        (<= MAX_MATCH_DIST_P3)
          (only when zero free same-brand SKUs exist in image)
P4        Synthetic fallback → prod_class_id = -1, logged
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict

logger = logging.getLogger(__name__)

# ── Tuneable thresholds ───────────────────────────────────────────────────────
MAX_MATCH_DIST_P2: float   = 500.0   # pixels – P2 / P2-reuse  brand+pkg nearest
MAX_MATCH_DIST_P3: float   = 350.0   # pixels – P3 / P3-reuse  brand-only fallback
IOU_DEDUP_THRESHOLD: float = 0.50    # IoU above which two boxes are duplicates

# ── Brand normalisation ───────────────────────────────────────────────────────
_BRAND_TOKENS: dict[str, str] = {
    "coke":      "coca-cola", "coca-cola": "coca-cola",
    "coca":      "coca-cola", "cola":      "coca-cola",
    "sprite":    "sprite",
    "fanta":     "fanta",
    "kinley":    "kinley",
    "thums":     "thums up",  "thumbs":    "thums up",
    "thumsup":   "thums up",
    "limca":     "limca",
    "maaza":     "maaza",
    "pepsi":     "pepsi",
    "mirinda":   "mirinda",
    "7up":       "7up",       "7-up":      "7up",
    "slice":     "slice",
    "sting":     "sting",
    "aquafina":  "aquafina",
}


def extract_brand(name: str) -> str:
    """Return canonical brand key, or '' for unrecognised names."""
    tokens = name.lower().replace("-", " ").split()
    for tok in tokens:
        if tok in _BRAND_TOKENS:
            return _BRAND_TOKENS[tok]
    return ""


# ── Package-type normalisation ────────────────────────────────────────────────
def extract_package_type(name: str) -> str:
    """Return: 'glass' | 'pet' | 'can' | 'soda' | 'water' | ''"""
    n = name.lower()
    if "glass" in n:
        return "glass"
    if "pet" in n or "bottle" in n:
        return "pet"
    if "can" in n:
        return "can"
    if "soda" in n:
        return "soda"
    if "water" in n:
        return "water"
    for colour in ("red", "blue", "orange", "green", "black"):
        if colour in n and "cap" in n:
            return "pet"
    return ""


# ── Geometry helpers ──────────────────────────────────────────────────────────
def _centroid(r: dict) -> tuple[float, float]:
    return ((r["x1"] + r["x2"]) / 2.0, (r["y1"] + r["y2"]) / 2.0)


def _dist(a: dict, b: dict) -> float:
    ax, ay = _centroid(a)
    bx, by = _centroid(b)
    return math.hypot(ax - bx, ay - by)


def _area(r: dict) -> float:
    return max(0.0, r["x2"] - r["x1"]) * max(0.0, r["y2"] - r["y1"])


def _iou(a: dict, b: dict) -> float:
    ix1 = max(a["x1"], b["x1"])
    iy1 = max(a["y1"], b["y1"])
    ix2 = min(a["x2"], b["x2"])
    iy2 = min(a["y2"], b["y2"])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter == 0.0:
        return 0.0
    union = _area(a) + _area(b) - inter
    return inter / union if union > 0 else 0.0


def _x_overlap(cap: dict, sku: dict) -> bool:
    """True if the cap's horizontal centre falls within the SKU's x-span."""
    cx = (cap["x1"] + cap["x2"]) / 2.0
    return sku["x1"] <= cx <= sku["x2"]


def _pkg_compat(cap_pkg: str, sku_pkg: str) -> bool:
    """
    Package types are compatible when either side is unknown ('')
    or they are the same.
    """
    return cap_pkg == "" or sku_pkg == "" or cap_pkg == sku_pkg


# ── IoU-based deduplication ───────────────────────────────────────────────────
def _dedup_by_iou(records: list, class_key: str) -> list:
    """
    Remove duplicate detections (IoU >= IOU_DEDUP_THRESHOLD) within the same
    (store_id, image_file_name, iteration_id, class_id) group.

    Keeps highest-confidence detection; falls back to largest area.

    NOTE: front-facing bottles have DIFFERENT class_ids for cap vs body, so
    they are never compared against each other and both are always kept.
    """
    if not records:
        return records

    groups: dict = defaultdict(list)
    for r in records:
        key = (r["store_id"], r["image_file_name"], r["iteration_id"], r[class_key])
        groups[key].append(r)

    kept = []
    total_removed = 0

    for _key, group in groups.items():
        group_sorted = sorted(
            group,
            key=lambda r: (-(r.get("confidence") or 0.0), -_area(r)),
        )
        accepted: list = []

        for candidate in group_sorted:
            if any(_iou(candidate, keeper) >= IOU_DEDUP_THRESHOLD for keeper in accepted):
                total_removed += 1
            else:
                accepted.append(candidate)

        kept.extend(accepted)

    if total_removed:
        logger.info(
            "IoU dedup removed %d duplicate(s) (iou_threshold=%.2f)",
            total_removed, IOU_DEDUP_THRESHOLD,
        )
    return kept


# ── Internal: free vs reuse pool selection ────────────────────────────────────
def _best_from_pool(
    cap: dict,
    candidates: list,
    used: set,
    max_dist: float,
    phase_label: str,
) -> dict | None:
    """
    Return the nearest SKU within *max_dist* from *candidates*.

    Strategy (controlled reuse):
    1. Try FREE slots first (id(sku) not in used).
    2. If no free slot qualifies → fall back to already-used slots.
       This handles the "3 caps, 1 bottle" scenario without forcing P4.

    Returns None if no candidate is within max_dist.
    """
    within_dist = [s for s in candidates if _dist(cap, s) <= max_dist]
    if not within_dist:
        return None

    free_pool = [s for s in within_dist if id(s) not in used]
    pool      = free_pool if free_pool else within_dist   # reuse if nothing free

    best = min(pool, key=lambda s: _dist(cap, s))

    if id(best) in used:
        logger.debug(
            "[%s-reuse] %s → %s dist=%.0fpx (no free slot; reusing claimed SKU)",
            phase_label, cap["_capname"], best["_name"], _dist(cap, best),
        )
    return best


# ── Core mapping ──────────────────────────────────────────────────────────────
def map_caps_to_skus(
    cap_records: list,
    sku_records: list,
    cap_class_names: dict,
    sku_class_names: dict,
) -> list:
    """
    For every cap record, find the best-matching SKU prod_class_id.

    Returns the (deduped) cap list with 'prod_class_id' and
    'prod_class_name' added to each dict.

    Mapping phases (in order):
        P1        – x-overlap + brand + pkg  (no distance cap)
        P2        – nearest brand+pkg        (<= MAX_MATCH_DIST_P2)
        P2-reuse  – same as P2 but allows already-claimed SKU
        P3        – nearest brand-only       (<= MAX_MATCH_DIST_P3)
        P3-reuse  – same as P3 but allows already-claimed SKU
        P4        – synthetic fallback (prod_class_id = -1)
    """

    # ── Step 0: IoU dedup ────────────────────────────────────────────────────
    before_cap, before_sku = len(cap_records), len(sku_records)
    cap_records = _dedup_by_iou(cap_records, "cap_class_id")
    sku_records  = _dedup_by_iou(sku_records,  "prod_class_id")
    logger.info(
        "After IoU dedup — caps: %d→%d, SKUs: %d→%d",
        before_cap, len(cap_records), before_sku, len(sku_records),
    )

    # ── Step 1: Annotate brand / pkg ─────────────────────────────────────────
    for c in cap_records:
        name = cap_class_names.get(c["cap_class_id"], "")
        c["_brand"]   = extract_brand(name)
        c["_pkg"]     = extract_package_type(name)
        c["_capname"] = name

    for s in sku_records:
        name = sku_class_names.get(s["prod_class_id"], "")
        s["_brand"] = extract_brand(name)
        s["_pkg"]   = extract_package_type(name)
        s["_name"]  = name

    # ── Step 2: Index SKUs per image ─────────────────────────────────────────
    sku_index: dict = defaultdict(list)
    for s in sku_records:
        img_key = (s["store_id"], s["image_file_name"], s["iteration_id"])
        sku_index[img_key].append(s)

    # ── Step 3: Track claimed SKU slots (soft — allows controlled reuse) ─────
    # `occupied[img_key]` = set of id(sku) already claimed by some cap.
    # This is used only to *prefer* free slots, not to hard-block reuse.
    occupied: dict = defaultdict(set)

    stats = {"p1": 0, "p2": 0, "p2r": 0, "p3": 0, "p3r": 0, "p4": 0,
             "p2_od": 0, "p3_od": 0}

    # ── Step 4: Map each cap ─────────────────────────────────────────────────
    for cap in cap_records:
        img_key  = (cap["store_id"], cap["image_file_name"], cap["iteration_id"])
        all_skus = sku_index.get(img_key, [])
        used     = occupied[img_key]
        brand    = cap["_brand"]
        pkg      = cap["_pkg"]

        # Unknown brand → straight to P4 (no random assignment)
        if not brand:
            _assign_p4(cap, stats)
            continue

        # ── P1: x-overlap + brand + compatible pkg (no distance limit) ───────
        p1_pool = [
            s for s in all_skus
            if s["_brand"] == brand
            and _pkg_compat(pkg, s["_pkg"])
            and _x_overlap(cap, s)
        ]
        if p1_pool:
            # Prefer free; fall back to reuse
            free_p1 = [s for s in p1_pool if id(s) not in used]
            best    = min(free_p1 or p1_pool, key=lambda s: _dist(cap, s))
            _assign(cap, best, used, stats, "p1" if id(best) not in used else "p1")
            used.add(id(best))
            logger.debug(
                "[P1] %s → %s dist=%.0fpx", cap["_capname"], best["_name"], _dist(cap, best)
            )
            continue

        # ── P2: nearest brand+pkg within MAX_MATCH_DIST_P2 ───────────────────
        p2_brand_pkg = [
            s for s in all_skus
            if s["_brand"] == brand and _pkg_compat(pkg, s["_pkg"])
        ]
        best = _best_from_pool(cap, p2_brand_pkg, used, MAX_MATCH_DIST_P2, "P2")
        if best is not None:
            reused = id(best) in used
            used.add(id(best))
            _assign(cap, best, used, stats, "p2r" if reused else "p2")
            logger.debug(
                "[P2%s] %s → %s dist=%.0fpx",
                "-reuse" if reused else "", cap["_capname"], best["_name"], _dist(cap, best),
            )
            continue

        # Log over-distance warning for P2
        if p2_brand_pkg:
            stats["p2_od"] += 1
            nd = min(_dist(cap, s) for s in p2_brand_pkg)
            logger.warning(
                "[P2-over-dist] %s brand=%s pkg=%s: "
                "nearest same-brand+pkg SKU=%.0fpx > limit=%.0fpx → P3",
                cap["_capname"], brand, pkg, nd, MAX_MATCH_DIST_P2,
            )

        # ── P3: nearest brand-only within MAX_MATCH_DIST_P3 ──────────────────
        p3_brand = [s for s in all_skus if s["_brand"] == brand]
        best = _best_from_pool(cap, p3_brand, used, MAX_MATCH_DIST_P3, "P3")
        if best is not None:
            reused = id(best) in used
            used.add(id(best))
            _assign(cap, best, used, stats, "p3r" if reused else "p3")
            logger.warning(
                "[P3%s] %s → %s (pkg mismatch OK; dist=%.0fpx)",
                "-reuse" if reused else "", cap["_capname"], best["_name"], _dist(cap, best),
            )
            continue

        # Log over-distance warning for P3
        if p3_brand:
            stats["p3_od"] += 1
            nd = min(_dist(cap, s) for s in p3_brand)
            logger.warning(
                "[P3-over-dist] %s brand=%s: "
                "nearest same-brand SKU=%.0fpx > limit=%.0fpx → P4",
                cap["_capname"], brand, nd, MAX_MATCH_DIST_P3,
            )

        # ── P4: synthetic fallback ────────────────────────────────────────────
        _assign_p4(cap, stats)

    logger.info(
        "cap_sku_mapper v3 | caps=%d | "
        "P1=%d P2=%d P2r=%d(od=%d) P3=%d P3r=%d(od=%d) P4=%d",
        len(cap_records),
        stats["p1"], stats["p2"], stats["p2r"], stats["p2_od"],
        stats["p3"], stats["p3r"], stats["p3_od"], stats["p4"],
    )
    return cap_records


# ── Assignment helpers ────────────────────────────────────────────────────────
def _assign(cap: dict, best: dict, used: set, stats: dict, stat_key: str) -> None:
    cap["prod_class_id"]   = best["prod_class_id"]
    cap["prod_class_name"] = best["_name"]
    stats[stat_key] += 1


def _assign_p4(cap: dict, stats: dict) -> None:
    brand    = cap.get("_brand", "")
    pkg      = cap.get("_pkg", "")
    synthetic = f"{brand} {pkg}".strip() if brand else cap["_capname"]
    cap["prod_class_id"]   = -1
    cap["prod_class_name"] = synthetic
    stats["p4"] += 1
    logger.warning(
        "[P4-synthetic] %s → '%s' (no SKU match; brand='%s')",
        cap["_capname"], synthetic, brand,
    )


# ── DB insertion ──────────────────────────────────────────────────────────────
def insert_mapped_cap_records(
    cur,
    cap_records: list,
    conn=None,
    chunk_size: int = 50,
) -> int:
    """
    Insert mapped caps into temp.cap_prediction_temp.
    P4 records (prod_class_id == -1) are inserted with NULL prod_class_id.
    """
    insert_sql = """
        INSERT INTO temp.cap_prediction_temp (
            store_id, image_file_name, s3path_annotated_file,
            iteration_id, cap_class_id, prod_class_id,
            x1, x2, y1, y2, shelfnumber, brand_name
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT DO NOTHING
    """
    rows = [
        (
            r["store_id"],
            r["image_file_name"],
            r.get("s3path_annotated_file", ""),
            r["iteration_id"],
            r["cap_class_id"],
            r["prod_class_id"] if r["prod_class_id"] != -1 else None,
            r["x1"], r["x2"], r["y1"], r["y2"],
            r.get("shelfnumber", 0),
            r.get("_brand", ""),
        )
        for r in cap_records
    ]

    inserted = 0
    for i in range(0, len(rows), chunk_size):
        chunk = rows[i : i + chunk_size]
        try:
            cur.executemany(insert_sql, chunk)
            if conn:
                conn.commit()
            inserted += len(chunk)
        except Exception as exc:
            logger.error("Failed inserting cap chunk %d–%d: %s", i, i + len(chunk), exc)
            raise

    logger.info("Total cap rows inserted: %d", inserted)
    return inserted


# ── Tuple ↔ dict helpers ──────────────────────────────────────────────────────
CAP_TUPLE_FIELDS = [
    "store_id", "image_file_name", "iteration_id",
    "cap_class_id", "x1", "x2", "y1", "y2",
    "prod_class_id", "shelfnumber", "s3path_annotated_file",
]
SKU_TUPLE_FIELDS = [
    "store_id", "image_file_name", "iteration_id",
    "prod_class_id", "x1", "x2", "y1", "y2",
    "shelfnumber", "brand_name", "s3path_annotated_file",
]


def cap_tuples_to_dicts(tuples: list) -> list:
    return [dict(zip(CAP_TUPLE_FIELDS, t)) for t in tuples]


def sku_tuples_to_dicts(tuples: list) -> list:
    return [dict(zip(SKU_TUPLE_FIELDS, t)) for t in tuples]