"""
chatgpt_analyzer.py  (YOLO-only mode)
======================================
Runs the activation YOLO model on every image and maps detected classes
directly to visibility class IDs.  The ChatGPT / LLM layer has been
removed entirely — YOLO is the sole inference engine.

Pipeline per image
------------------
1. Run activation YOLO.
2. For each detected class:
     • If the class name is in activation_mappings  → record value = "Y".
     • If the class name is "others" / unmapped      → discard silently.
3. Upload the YOLO-annotated frame (with "others" boxes stripped) to S3.
4. Build result rows and return.

Entry point
-----------
run_yolo_analysis(...)  – drop-in replacement for the old run_chatgpt_analysis.
The function signature is kept identical so main.py only needs a small rename.
"""

import csv
import copy
import logging
import os
import tempfile
import time
from datetime import datetime

from ultralytics import YOLO

from app.config_loader import load_config, load_json_classes
from app.db_handler import (
    close_db_connection,
    get_classtext,
    insert_ollama_results,
)

# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

_VISICOOLER_SUBCATS = {601, 602, 603, 604, 605}

# ---------------------------------------------------------------------------
# Activation YOLO — singleton, lazy-loaded once per process
# ---------------------------------------------------------------------------
_ACTIVATION_YOLO = None


def get_activation_yolo(model_path):
    global _ACTIVATION_YOLO
    if _ACTIVATION_YOLO is None:
        logger.info(f"Loading activation YOLO: {model_path}")
        _ACTIVATION_YOLO = YOLO(model_path)
    return _ACTIVATION_YOLO


def run_activation_yolo(image_path, model_path, conf_threshold=0.3, unmapped_names=None):
    """
    Run the activation YOLO model on one image.

    Parameters
    ----------
    unmapped_names : set[str] | None
        Class names (lowercase) whose bounding boxes should be stripped from
        the annotated output image.  Defaults to {"others"}.

    Returns
    -------
    detected  : set[str]
        All detected lowercase class names (including unmapped ones).
    annot_bgr : np.ndarray | None
        BGR annotated frame with only *mapped* boxes drawn, or None if
        plotting is unavailable.
    """
    if unmapped_names is None:
        unmapped_names = {"others"}

    model = get_activation_yolo(model_path)
    results = model(image_path, conf=conf_threshold, verbose=False)
    detected = set()
    annot_bgr = None

    for r in results:
        for cls in r.boxes.cls:
            class_name = model.names[int(cls)].lower().replace(" ", "_")
            detected.add(class_name)
            logger.info(
                f"  [YOLO] detected '{class_name}' in {os.path.basename(image_path)}"
            )

        # Build annotated image with unmapped (others) boxes removed
        try:
            r_clean = copy.deepcopy(r)

            keep_idx = [
                i for i, c in enumerate(r_clean.boxes.cls)
                if model.names[int(c)].lower().replace(" ", "_") not in unmapped_names
            ]

            if keep_idx:
                r_clean.boxes = r_clean.boxes[keep_idx]
                annot_bgr = r_clean.plot()
                logger.debug(
                    f"  YOLO annotated: {len(keep_idx)} mapped box(es) drawn "
                    f"(others/unmapped excluded)"
                )
            else:
                # All detections were unmapped — save original image as annotated
                try:
                    import cv2 as _cv2
                    annot_bgr = _cv2.imread(image_path)
                except Exception:
                    annot_bgr = None
                logger.debug(
                    "  YOLO annotated: all boxes unmapped — original image used"
                )
        except Exception as plot_err:
            logger.debug(f"  YOLO .plot() failed: {plot_err}")
            annot_bgr = None

    return detected, annot_bgr


# ---------------------------------------------------------------------------
# Activation mappings
# ---------------------------------------------------------------------------
ACTIVATION_MAPPINGS = {
    "bar_signage":        1024,
    "signage":            1024,
    "combo_board":        1022,
    "dps":                1053,
    "menu_board":         1023,
    "pillar_branding":    1040,
    "poster":             1019,
    "rgb_crate_stacking": 1056,
    "shelf_display":      1064,
    "table_sticker":      1027,
    "streamer":           1020,
    # "others" is intentionally absent — detections with this name are ignored
}


# ---------------------------------------------------------------------------
# Per-image processing — YOLO only
# ---------------------------------------------------------------------------
def process_single_image(
    image_info,
    activation_yolo_model,
    activation_conf_threshold,
    class_ids,
    s3_handler,
    s3_annotated_folder,
    classtext_cache,
    modelname="yolo_activation",
):
    """
    Run YOLO on one image and build result rows.

    Decision table
    ──────────────────────────────────────────────────────────────────────────
    YOLO result                   | Action
    ──────────────────────────────|───────────────────────────────────────────
    ≥1 mapped class detected      | Record each mapped class as value = "Y".
                                  | "others" / unmapped boxes stripped from
                                  | annotated image but otherwise ignored.
    Only "others" / unmapped      | No result rows produced.
    No detections                 | No result rows produced.
    YOLO model not configured     | No result rows produced.
    ──────────────────────────────────────────────────────────────────────────
    """
    fileseqid, storename, filename, local_path, s3_key, storeid, subcategory_id = image_info

    if subcategory_id in _VISICOOLER_SUBCATS:
        logger.debug(f"  Skipping visicooler subcategory {subcategory_id}: {filename}")
        return []

    if not os.path.exists(local_path):
        logger.warning(f"  Local file missing, skipping: {local_path}")
        return []

    results = []

    try:
        logger.info(f"Processing: {filename}")

        # ── Step 1: Run YOLO ─────────────────────────────────────────────────
        yolo_output = {}        # {str_class_id: "Y"}
        yolo_annot_bgr = None

        if activation_yolo_model:
            activation_detected, yolo_annot_bgr = run_activation_yolo(
                local_path, activation_yolo_model, activation_conf_threshold
            )

            for detected_name in activation_detected:
                if detected_name in ACTIVATION_MAPPINGS:
                    cid = str(ACTIVATION_MAPPINGS[detected_name])
                    yolo_output[cid] = "Y"
                    logger.info(
                        f"  → YOLO mapped '{detected_name}' → class {cid} = Y"
                    )
                else:
                    logger.info(
                        f"  → YOLO '{detected_name}' is unmapped/others — discarded"
                    )
        else:
            logger.warning(f"  No YOLO model configured — skipping {filename}")

        # ── Step 2: Build result rows ─────────────────────────────────────────
        now = datetime.now()
        s3_annot = f"{s3_annotated_folder}/{filename}"
        rowid = 1   # placeholder — globally unique rowids assigned in run_yolo_analysis

        seen_classids = set()
        for cid, val in yolo_output.items():
            if cid not in class_ids:
                continue
            int_cid = int(cid)
            if int_cid in seen_classids:
                logger.warning(
                    f"  Duplicate classid {int_cid} for {filename} — skipping extra row"
                )
                continue
            seen_classids.add(int_cid)
            results.append({
                "rowid":                 rowid,
                "modelname":             modelname,
                "imagefilename":         filename,
                "classid":               int_cid,
                "classtext":             classtext_cache.get(int_cid, "Unknown"),
                "value":                 val,
                "inference":             1.0,
                "modelrun":              now,
                "processed_flag":        "N",
                "storeid":               storeid,
                "storename":             storename,
                "s3path_actual_file":    s3_key,
                "s3path_annotated_file": s3_annot,
            })
            rowid += 1

        # ── Step 3: Upload annotated image to S3 ─────────────────────────────
        try:
            if yolo_annot_bgr is not None:
                import cv2 as _cv2
                ext = os.path.splitext(filename)[1] or ".jpg"
                with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                    tmp_path = tmp.name
                try:
                    encode_ok = _cv2.imwrite(tmp_path, yolo_annot_bgr)
                    if encode_ok:
                        s3_handler.upload_file_to_s3(tmp_path, s3_annot)
                        logger.info(f"  Uploaded YOLO-annotated image → {s3_annot}")
                    else:
                        logger.warning(
                            "  cv2.imwrite failed for annotated image; uploading original"
                        )
                        s3_handler.upload_file_to_s3(local_path, s3_annot)
                finally:
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass
            else:
                # No annotated frame available — upload original image
                s3_handler.upload_file_to_s3(local_path, s3_annot)
                logger.info(f"  Uploaded original image as annotated → {s3_annot}")

        except Exception as upload_err:
            logger.warning(f"  S3 upload failed for {filename}: {upload_err}")

    except Exception as e:
        logger.error(f"  Error processing {filename}: {e}", exc_info=True)

    return results


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def run_yolo_analysis(
    image_paths,
    image_folder,
    output_csv,
    config_path,
    class_ids_path,
    s3_handler,
    s3_annotated_folder,
    db_config,
    cyclecountid,
    stagingid,
):
    """
    End-to-end YOLO-only analysis pipeline.

    Identical call signature to the old run_chatgpt_analysis so that
    main.py only needs to rename the call.

    Steps
    -----
    1. Load config + YOLO settings
    2. Load class IDs
    3. Pre-fetch classtext values from DB, then close connection
    4. Filter images (skip visicooler subcategories + missing files)
    5. Sequential YOLO inference
    6. Log statistics
    7. Reopen DB, fetch max existing rowid for batch-safe continuation
    8. Deduplicate against already-inserted (image, classid) pairs
    9. Assign globally-unique rowids
    10. Write CSV
    11. Chunked DB insert with per-chunk commit + auto-reconnect

    Returns (all_results, output_csv)
    """
    import pg8000.dbapi as pg

    # ── 1. Load config ────────────────────────────────────────────────────────
    config = load_config(config_path)
    ollama_cfg = config.get("ollama_config", {})

    activation_yolo_model = ollama_cfg.get("activation_yolo_model")
    activation_conf_threshold = float(
        ollama_cfg.get("activation_conf_threshold", 0.3)
    )
    output_csv = ollama_cfg.get("output_csv", output_csv)
    modelname = "yolo_activation"

    if not activation_yolo_model:
        logger.error(
            "No 'activation_yolo_model' found in ollama_config. "
            "Add the model path to config.json."
        )
        return [], None

    logger.info(
        f"YOLO Analyzer | model={activation_yolo_model} "
        f"| conf={activation_conf_threshold} | stagingid={stagingid}"
    )

    # ── 2. Load class IDs ─────────────────────────────────────────────────────
    class_ids = load_json_classes(class_ids_path)

    # ── 3. Pre-fetch classtext; close DB before inference ─────────────────────
    conn = pg.connect(
        host=db_config["host"],
        port=db_config["port"],
        database=db_config["database"],
        user=db_config["user"],
        password=db_config["password"],
    )
    cur = conn.cursor()
    logger.info("DB connected (classtext pre-fetch)")

    classtext_cache = {}
    for cid in range(1018, 1054):
        classtext_cache[cid] = get_classtext(cur, cid)

    close_db_connection(conn, cur)
    logger.info("DB closed before inference")

    # ── 4. Filter images ──────────────────────────────────────────────────────
    images_to_process = [
        img for img in image_paths
        if img[6] not in _VISICOOLER_SUBCATS and os.path.exists(img[3])
    ]
    total_images = len(images_to_process)
    logger.info(f"Images to process: {total_images}")

    # ── 5. Sequential inference ───────────────────────────────────────────────
    all_results = []
    for idx, img_info in enumerate(images_to_process, start=1):
        logger.info(f"[{idx}/{total_images}]")
        rows = process_single_image(
            img_info,
            activation_yolo_model,
            activation_conf_threshold,
            class_ids,
            s3_handler,
            s3_annotated_folder,
            classtext_cache,
            modelname=modelname,
        )
        all_results.extend(rows)

    # ── 6. Statistics ─────────────────────────────────────────────────────────
    logger.info("=" * 60)
    logger.info("YOLO ANALYZER STATISTICS:")
    logger.info(f"  Total images processed : {total_images}")
    logger.info(f"  Total result rows      : {len(all_results)}")
    logger.info(f"  stagingid              : {stagingid}")
    logger.info(f"  Scope                  : class IDs 1018-1064 (mapped)")
    logger.info("=" * 60)

    # ── 7. Reopen DB; fetch max rowid + already-inserted (image,class) pairs ──
    conn = pg.connect(
        host=db_config["host"],
        port=db_config["port"],
        database=db_config["database"],
        user=db_config["user"],
        password=db_config["password"],
    )
    cur = conn.cursor()

    try:
        cur.execute("SELECT 1")
    except Exception as e:
        logger.warning(f"DB ping failed, reconnecting: {e}")
        close_db_connection(conn, cur)
        conn = pg.connect(
            host=db_config["host"],
            port=db_config["port"],
            database=db_config["database"],
            user=db_config["user"],
            password=db_config["password"],
        )
        cur = conn.cursor()

    cur.execute(
        "SELECT COALESCE(MAX(rowid), 0) FROM orgi.visibilityitemsstaging "
        "WHERE stagingid = %s",
        (stagingid,),
    )
    max_existing_rowid = int(cur.fetchone()[0])
    logger.info(
        f"Max existing rowid for stagingid {stagingid}: {max_existing_rowid} "
        f"— new rows start from {max_existing_rowid + 1}"
    )

    # ── 8. Cross-batch duplicate guard ───────────────────────────────────────
    cur.execute(
        "SELECT imagefilename, classid FROM orgi.visibilityitemsstaging "
        "WHERE stagingid = %s",
        (stagingid,),
    )
    already_inserted = set(
        (row[0], int(row[1])) for row in cur.fetchall()
    )
    if already_inserted:
        logger.info(
            f"Cross-batch dedup: {len(already_inserted)} (image, classid) pairs "
            f"already in DB for stagingid {stagingid} — will skip those"
        )

    deduped_results = []
    skipped_dupes = 0
    for r in all_results:
        key = (r["imagefilename"], r["classid"])
        if key in already_inserted:
            skipped_dupes += 1
        else:
            deduped_results.append(r)
            already_inserted.add(key)

    if skipped_dupes:
        logger.warning(
            f"Skipped {skipped_dupes} duplicate (imagefilename, classid) rows "
            f"already present for stagingid {stagingid}"
        )
    all_results = deduped_results

    # ── 9. Assign globally-unique rowids ──────────────────────────────────────
    for global_idx, result in enumerate(all_results, start=max_existing_rowid + 1):
        result["rowid"] = global_idx

    # ── 10. Write CSV ─────────────────────────────────────────────────────────
    if all_results:
        csv_dir = os.path.dirname(output_csv)
        if csv_dir:
            os.makedirs(csv_dir, exist_ok=True)
        with open(output_csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=all_results[0].keys())
            writer.writeheader()
            writer.writerows(all_results)
        logger.info(f"CSV written → {output_csv}  ({len(all_results)} rows)")
    else:
        logger.warning("No results produced — CSV not written.")
        output_csv = None

    # ── 11. Chunked DB insert with per-chunk commit + auto-reconnect ──────────
    if all_results:
        insert_ollama_results(
            cur, stagingid, all_results, modelname,
            s3_annotated_folder, image_paths,
            conn=conn, db_config=db_config,
        )

    try:
        conn.commit()
    except Exception:
        pass  # per-chunk commits already done inside insert_ollama_results

    close_db_connection(conn, cur)
    logger.info("DB insert completed")

    return all_results, output_csv


# ---------------------------------------------------------------------------
# Backwards-compatibility alias
# run_chatgpt_analysis is kept so any external caller doesn't break
# ---------------------------------------------------------------------------
run_chatgpt_analysis = run_yolo_analysis