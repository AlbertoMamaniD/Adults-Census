import contextlib
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.config import settings
from app.database.models import Prediction, TrainingDataset

logger = logging.getLogger("dataset_ingestion_service")

_validated_write_thread_lock = threading.Lock()


@contextlib.contextmanager
def cross_process_validated_write_lock(artifacts_dir: Path):
    """
    Serializa escrituras en registros validados (ingesta CSV y validación manual)
    entre hilos y procesos en entornos SQLite/locales (complementando pg_advisory_xact_lock en PostgreSQL).
    """
    lock_file = artifacts_dir / ".validated_write.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with _validated_write_thread_lock:
        f = open(lock_file, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                while True:
                    try:
                        f.seek(0)
                        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        time.sleep(0.02)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                f.close()
            except Exception:
                pass

MAX_DATASET_ROWS = 100_000
MAX_TOTAL_VALIDATED_ROWS = 200_000
MAX_DATASET_COLUMNS = 50
MAX_CATEGORICAL_CARDINALITY = 100
MAX_FILENAME_LENGTH = 255
DB_BATCH_SIZE = 1000
SQLITE_INSERT_BATCH_SIZE = 110  # 110 filas * 9 columnas = 990 parámetros (< límite 999 en SQLite < 3.32)
HASH_LOOKUP_BATCH_SIZE = 5000

REQUIRED_FEATURE_COLS = (
    "age",
    "workclass",
    "education_num",
    "marital_status",
    "occupation",
    "relationship",
    "race",
    "sex",
    "hours_per_week",
)

ALL_FEATURE_COLS = (
    "age",
    "workclass",
    "education_num",
    "marital_status",
    "occupation",
    "relationship",
    "race",
    "sex",
    "capital_gain",
    "capital_loss",
    "hours_per_week",
    "native_country",
)

CATEGORICAL_COLS = (
    "workclass",
    "marital_status",
    "occupation",
    "relationship",
    "race",
    "sex",
    "native_country",
)

NULL_TEXT_TOKENS = {"", "nan", "null", "none", "n/a", "na"}


def normalize_column_name(col: str) -> str:
    """Normaliza nombres de columnas censales admitiendo BOM, guiones, espacios y puntos."""
    return str(col).lstrip("\ufeff").strip().lower().replace("-", "_").replace(".", "_").replace(" ", "_")


def normalize_target_label(raw_value: Any) -> Optional[str]:
    """Valida y normaliza la etiqueta objetivo estrictamente a '>50K' o '<=50K'."""
    if raw_value is None:
        return None
    cleaned = str(raw_value).strip().rstrip(".")
    if cleaned in (">50K", "<=50K"):
        return cleaned
    return None


def _decode_csv_bytes(csv_bytes: Union[bytes, bytearray, memoryview]) -> str:
    """Decodifica CSV tolerando UTF-8 con/sin BOM y codificación Windows/Latin-1 sin duplicar buffers."""
    raw = bytes(csv_bytes) if isinstance(csv_bytes, memoryview) else csv_bytes
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _detect_delimiter(header_line: str) -> str:
    """Detecta automáticamente el separador del CSV (',', ';' de Excel en español o tabulador)."""
    counts = {
        ",": header_line.count(","),
        ";": header_line.count(";"),
        "\t": header_line.count("\t"),
    }
    best_delim = max(counts, key=lambda k: counts[k])
    return best_delim if counts[best_delim] > 0 else ","


def _parse_strict_int(raw_value: Any, min_val: int, max_val: int, field_name: str) -> Tuple[Optional[int], Optional[str]]:
    text_val = str(raw_value).strip() if raw_value is not None else ""
    if text_val.lower() in NULL_TEXT_TOKENS:
        return None, f"{field_name} vacío"
    try:
        num = float(text_val)
    except (ValueError, TypeError):
        return None, f"{field_name} no numérico ('{text_val}')"
    if not math.isfinite(num) or not num.is_integer():
        return None, f"{field_name} debe ser entero ('{text_val}')"
    int_val = int(num)
    if int_val < min_val or int_val > max_val:
        return None, f"{field_name} fuera de rango ({int_val}, esperado {min_val}-{max_val})"
    return int_val, None


def _parse_strict_float(raw_value: Any, min_val: float, max_val: float, field_name: str) -> Tuple[Optional[float], Optional[str]]:
    text_val = str(raw_value).strip() if raw_value is not None else ""
    if text_val.lower() in NULL_TEXT_TOKENS:
        return None, f"{field_name} vacío"
    try:
        num = float(text_val)
    except (ValueError, TypeError):
        return None, f"{field_name} no numérico ('{text_val}')"
    if not math.isfinite(num):
        return None, f"{field_name} no finito"
    if num < min_val or num > max_val:
        return None, f"{field_name} fuera de rango ({num}, esperado {min_val}-{max_val})"
    return round(num, 4), None


def _parse_strict_category(raw_value: Any, field_name: str) -> Tuple[Optional[str], Optional[str]]:
    text_val = str(raw_value).strip() if raw_value is not None else ""
    if text_val.lower() in NULL_TEXT_TOKENS:
        return None, f"{field_name} vacío"
    if len(text_val) > 100:
        return None, f"{field_name} excede 100 caracteres"
    if text_val == "?":
        return "Unknown", None
    return text_val, None


def normalize_input_features(input_data: Dict[str, Any]) -> Dict[str, Any]:
    """Genera el diccionario normalizado canónico con exactamente las 12 características."""
    return {
        "age": int(input_data["age"]),
        "workclass": "Unknown" if str(input_data["workclass"]).strip() == "?" else str(input_data["workclass"]).strip(),
        "education_num": int(input_data["education_num"]),
        "marital_status": "Unknown" if str(input_data["marital_status"]).strip() == "?" else str(input_data["marital_status"]).strip(),
        "occupation": "Unknown" if str(input_data["occupation"]).strip() == "?" else str(input_data["occupation"]).strip(),
        "relationship": "Unknown" if str(input_data["relationship"]).strip() == "?" else str(input_data["relationship"]).strip(),
        "race": "Unknown" if str(input_data["race"]).strip() == "?" else str(input_data["race"]).strip(),
        "sex": "Unknown" if str(input_data["sex"]).strip() == "?" else str(input_data["sex"]).strip(),
        "capital_gain": round(float(input_data.get("capital_gain", 0.0)), 4),
        "capital_loss": round(float(input_data.get("capital_loss", 0.0)), 4),
        "hours_per_week": int(input_data["hours_per_week"]),
        "native_country": "Unknown" if str(input_data.get("native_country", "United-States")).strip() == "?" else str(input_data.get("native_country", "United-States")).strip(),
    }


def compute_record_hash(input_data: Dict[str, Any], actual_class: str) -> str:
    """Calcula un hash SHA-256 determinístico de las 12 características normalizadas y el resultado real."""
    canonical = {
        "features": normalize_input_features(input_data),
        "actual_class": str(actual_class).strip().rstrip("."),
    }
    serialized = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def validate_csv_row(
    raw_row: Dict[str, Any],
    norm_col_map: Dict[str, str],
    target_key: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    """
    Valida una fila individual del CSV.
    Retorna (normalized_input_data, actual_class, error_reason).
    Si error_reason no es None, la fila se marca como inválida y no se carga.
    """
    age, err = _parse_strict_int(raw_row.get(norm_col_map["age"]), 17, 100, "age")
    if err:
        return None, None, err

    education_num, err = _parse_strict_int(raw_row.get(norm_col_map["education_num"]), 1, 16, "education_num")
    if err:
        return None, None, err

    hours_per_week, err = _parse_strict_int(raw_row.get(norm_col_map["hours_per_week"]), 1, 100, "hours_per_week")
    if err:
        return None, None, err

    if "capital_gain" in norm_col_map:
        capital_gain, err = _parse_strict_float(raw_row.get(norm_col_map["capital_gain"]), 0.0, 1_000_000.0, "capital_gain")
        if err:
            return None, None, err
    else:
        capital_gain = 0.0

    if "capital_loss" in norm_col_map:
        capital_loss, err = _parse_strict_float(raw_row.get(norm_col_map["capital_loss"]), 0.0, 1_000_000.0, "capital_loss")
        if err:
            return None, None, err
    else:
        capital_loss = 0.0

    workclass, err = _parse_strict_category(raw_row.get(norm_col_map["workclass"]), "workclass")
    if err:
        return None, None, err

    marital_status, err = _parse_strict_category(raw_row.get(norm_col_map["marital_status"]), "marital_status")
    if err:
        return None, None, err

    occupation, err = _parse_strict_category(raw_row.get(norm_col_map["occupation"]), "occupation")
    if err:
        return None, None, err

    relationship, err = _parse_strict_category(raw_row.get(norm_col_map["relationship"]), "relationship")
    if err:
        return None, None, err

    race, err = _parse_strict_category(raw_row.get(norm_col_map["race"]), "race")
    if err:
        return None, None, err

    sex, err = _parse_strict_category(raw_row.get(norm_col_map["sex"]), "sex")
    if err:
        return None, None, err

    if "native_country" in norm_col_map:
        native_country, err = _parse_strict_category(raw_row.get(norm_col_map["native_country"]), "native_country")
        if err:
            return None, None, err
    else:
        native_country = "United-States"

    raw_target = raw_row.get(norm_col_map[target_key])
    actual_class = normalize_target_label(raw_target)
    if not actual_class:
        return None, None, f"etiqueta objetivo inválida ('{str(raw_target).strip()}')"

    normalized = {
        "age": age,
        "workclass": workclass,
        "education_num": education_num,
        "marital_status": marital_status,
        "occupation": occupation,
        "relationship": relationship,
        "race": race,
        "sex": sex,
        "capital_gain": capital_gain,
        "capital_loss": capital_loss,
        "hours_per_week": hours_per_week,
        "native_country": native_country,
    }
    return normalized, actual_class, None


def _bulk_insert_predictions(db: Session, rows_to_insert: List[Dict[str, Any]]) -> int:
    """
    Inserción masiva autoritativa (Qodo Finding #11):
      - En PostgreSQL/Supabase usa `psycopg2.extras.execute_values(..., fetch=True)` con
        `ON CONFLICT (...) DO NOTHING RETURNING id` para devolver el conteo exacto de filas insertadas.
      - En SQLite usa `INSERT ... ON CONFLICT DO NOTHING` por lotes y cuenta exactamente
        las filas efectivamente agregadas (sin fallar por colisiones de unicidad concurrentes).
    """
    if not rows_to_insert:
        return 0

    dialect_name = db.bind.dialect.name if db.bind is not None else "sqlite"
    if dialect_name == "postgresql":
        from psycopg2.extras import execute_values

        raw_conn = db.connection().connection
        sql = (
            "INSERT INTO predictions "
            "(model_version, input_data, predicted_class, actual_class, validated_at, probability, latency_ms, source, row_hash) "
            "VALUES %s "
            "ON CONFLICT (row_hash) WHERE source = 'csv_upload' AND row_hash IS NOT NULL DO NOTHING "
            "RETURNING id"
        )
        tuples = [
            (
                None,
                json.dumps(r["input_data"], ensure_ascii=False),
                None,
                r["actual_class"],
                r["validated_at"],
                None,
                None,
                "csv_upload",
                r["row_hash"],
            )
            for r in rows_to_insert
        ]
        actually_inserted = 0
        with raw_conn.cursor() as cur:
            for start in range(0, len(tuples), DB_BATCH_SIZE):
                chunk = tuples[start : start + DB_BATCH_SIZE]
                returned = execute_values(
                    cur,
                    sql,
                    chunk,
                    template="(%s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s)",
                    page_size=DB_BATCH_SIZE,
                    fetch=True,
                )
                actually_inserted += len(returned)
        return actually_inserted

    # SQLite: inserción idempotente acotada a <= 960 parámetros por sentencia (Qodo Finding #13)
    actually_inserted = 0
    for start in range(0, len(rows_to_insert), SQLITE_INSERT_BATCH_SIZE):
        batch = rows_to_insert[start : start + SQLITE_INSERT_BATCH_SIZE]
        stmt = sqlite_insert(Prediction.__table__).values(batch).on_conflict_do_nothing()
        res = db.execute(stmt)
        if res.rowcount is not None and res.rowcount >= 0:
            actually_inserted += int(res.rowcount)
    return actually_inserted


def ingest_csv_bytes_to_db(csv_bytes: Union[bytes, bytearray], filename: str, db: Session) -> Dict[str, Any]:
    """
    Lee un CSV completamente en memoria (sin almacenar archivos en disco):
      - Tolera UTF-8 BOM, Latin-1 y separadores ',' / ';' (Excel en español) / tabulador.
      - Rechaza cabeceras duplicadas o equivalentes tras normalización (Qodo Finding #4).
      - Valida longitud de nombre de archivo y cuota global de filas entrenables (Qodo Findings #5 y #6).
      - Valida fila por fila: filas con columnas extra/faltantes o datos inválidos se cuentan
        como inválidas SIN abortar el resto del lote.
      - Compara cada fila válida contra la base de datos por row_hash y usa inserción autoritativa
        para evitar sobreconteos ante subidas concurrentes entre workers (Qodo Finding #11).
    """
    clean_filename = Path(filename or "").name.strip()
    if not clean_filename:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nombre de archivo inválido.",
        )
    if len(clean_filename) > MAX_FILENAME_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El nombre del archivo supera el máximo permitido de {MAX_FILENAME_LENGTH} caracteres.",
        )

    if not csv_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo proporcionado está vacío (0 bytes).",
        )

    # Qodo PR #7 Finding #5: Reutilizar un único StringIO con escaneo perezoso de la primera
    # línea no vacía (sin materializar `splitlines()` ni duplicar el buffer de texto en RAM).
    text_stream = io.StringIO(_decode_csv_bytes(csv_bytes))
    first_non_empty = None
    for line in text_stream:
        if line.strip():
            first_non_empty = line
            break
    if not first_non_empty:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo CSV está vacío.",
        )

    delimiter = _detect_delimiter(first_non_empty)
    text_stream.seek(0)

    try:
        reader = csv.reader(text_stream, delimiter=delimiter)
        raw_headers = None
        for row in reader:
            if any(cell.strip() for cell in row):
                raw_headers = row
                break
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Error de formato al analizar la cabecera del archivo CSV: {str(exc)}",
        )

    if not raw_headers:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo CSV no contiene cabecera válida.",
        )

    num_header_cols = len(raw_headers)
    if num_header_cols > MAX_DATASET_COLUMNS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El dataset contiene {num_header_cols} columnas, superando el límite máximo permitido de {MAX_DATASET_COLUMNS}.",
        )

    # Validación estricta de unicidad de cabeceras brutas y normalizadas (Qodo Finding #4)
    seen_raw_headers: Set[str] = set()
    duplicate_headers: List[str] = []
    norm_col_map: Dict[str, str] = {}
    for raw_col in raw_headers:
        raw_trimmed = str(raw_col).lstrip("\ufeff").strip()
        norm_name = normalize_column_name(raw_col)
        if not norm_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El archivo CSV contiene una columna con cabecera vacía.",
            )
        if raw_trimmed in seen_raw_headers or norm_name in norm_col_map:
            duplicate_headers.append(f"'{raw_trimmed}' -> '{norm_name}'")
        else:
            seen_raw_headers.add(raw_trimmed)
            norm_col_map[norm_name] = raw_col

    if duplicate_headers:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "El archivo CSV contiene columnas duplicadas o equivalentes tras normalización: "
                f"{', '.join(duplicate_headers)}."
            ),
        )
    missing_features = set(REQUIRED_FEATURE_COLS) - set(norm_col_map.keys())
    if missing_features:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El archivo CSV carece de las siguientes columnas requeridas: {sorted(list(missing_features))}",
        )

    target_key = None
    for candidate in ("income", "class", "target"):
        if candidate in norm_col_map:
            target_key = candidate
            break

    if not target_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo CSV debe incluir obligatoriamente la columna objetivo 'income' (o 'class'/'target') con etiquetas '<=50K' y '>50K'.",
        )

    # 1. Validación fila por fila (tolerando filas mal formadas con columnas de más o de menos)
    total_rows = 0
    invalid_rows = 0
    duplicate_rows = 0
    sample_errors: List[str] = []
    seen_in_file: Set[str] = set()
    candidates: List[Tuple[str, Dict[str, Any], str]] = []
    category_values: Dict[str, Set[str]] = {c: set() for c in CATEGORICAL_COLS}

    line_num = 1
    for row_vals in reader:
        line_num += 1
        # Ignorar líneas completamente en blanco (ej. salto final de archivo)
        if not row_vals or not any(cell.strip() for cell in row_vals):
            continue

        total_rows += 1
        if total_rows > MAX_DATASET_ROWS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"El dataset supera el límite máximo permitido de {MAX_DATASET_ROWS} filas.",
            )

        if len(row_vals) != num_header_cols:
            invalid_rows += 1
            if len(sample_errors) < 10:
                sample_errors.append(
                    f"Fila {line_num}: número de columnas incorrecto (esperadas {num_header_cols}, encontradas {len(row_vals)})"
                )
            continue

        raw_row = dict(zip(raw_headers, row_vals))
        normalized, actual_class, error_reason = validate_csv_row(raw_row, norm_col_map, target_key)
        if error_reason is not None or normalized is None or actual_class is None:
            invalid_rows += 1
            if len(sample_errors) < 10:
                sample_errors.append(f"Fila {line_num}: {error_reason}")
            continue

        row_hash = compute_record_hash(normalized, actual_class)
        if row_hash in seen_in_file:
            duplicate_rows += 1
            continue

        seen_in_file.add(row_hash)
        for cat_col in CATEGORICAL_COLS:
            category_values[cat_col].add(normalized[cat_col])
        candidates.append((row_hash, normalized, actual_class))

    if total_rows == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo CSV no contiene filas de datos.",
        )

    # Protección contra cardinalidad categórica extrema (anti-DoS de OneHotEncoder)
    for cat_col, vals in category_values.items():
        if len(vals) > MAX_CATEGORICAL_CARDINALITY:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"La columna categórica '{cat_col}' supera la cardinalidad máxima permitida ({MAX_CATEGORICAL_CARDINALITY} valores únicos). Detectados: {len(vals)}.",
            )

    # 2 y 3. Serializar lookup -> cuota -> inserción -> commit entre ingesta CSV y validación manual
    # (pg_advisory_xact_lock en PostgreSQL; cross_process_validated_write_lock en SQLite/local)
    dialect_name = db.bind.dialect.name if db.bind is not None else "sqlite"
    write_lock_cm = (
        contextlib.nullcontext()
        if dialect_name == "postgresql"
        else cross_process_validated_write_lock(settings.ARTIFACTS_DIR)
    )

    with write_lock_cm:
        if dialect_name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(742199)"))

        existing_hashes: Set[str] = set()
        candidate_hashes = [c[0] for c in candidates]
        # En SQLite el límite de parámetros es 999; en PostgreSQL soporta lotes de 5000 para reducir roundtrips de red
        lookup_batch = HASH_LOOKUP_BATCH_SIZE if dialect_name == "postgresql" else 500
        for start in range(0, len(candidate_hashes), lookup_batch):
            batch_hashes = candidate_hashes[start : start + lookup_batch]
            found = (
                db.query(Prediction.row_hash)
                .filter(Prediction.row_hash.in_(batch_hashes))
                .all()
            )
            for (h,) in found:
                if h:
                    existing_hashes.add(h)

        ingested_at = datetime.now(timezone.utc)
        rows_to_insert: List[Dict[str, Any]] = []
        for row_hash, normalized, actual_class in candidates:
            if row_hash in existing_hashes:
                duplicate_rows += 1
                continue
            rows_to_insert.append(
                {
                    "model_version": None,
                    "input_data": normalized,
                    "predicted_class": None,
                    "actual_class": actual_class,
                    "validated_at": ingested_at,
                    "probability": None,
                    "latency_ms": None,
                    "source": "csv_upload",
                    "row_hash": row_hash,
                }
            )

        # Cuota global de registros validados en BD para acotar memoria de entrenamiento (Qodo Finding #5)
        current_trainable_count = db.query(Prediction).filter(Prediction.actual_class.isnot(None)).count()
        if current_trainable_count + len(rows_to_insert) > MAX_TOTAL_VALIDATED_ROWS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"La carga excede la cuota global máxima de {MAX_TOTAL_VALIDATED_ROWS:,} registros validados en BD "
                    f"(actuales: {current_trainable_count:,}, nuevos en lote: {len(rows_to_insert):,})."
                ),
            )

        # 3. Inserción masiva autoritativa en la tabla predictions (cero archivos en disco)
        try:
            actually_inserted = _bulk_insert_predictions(db, rows_to_insert)
            skipped_on_conflict = max(0, len(rows_to_insert) - actually_inserted)
            inserted_rows = actually_inserted
            duplicate_rows += skipped_on_conflict

            db_record = TrainingDataset(
                filename=clean_filename,
                row_count=inserted_rows,
                total_rows=total_rows,
                inserted_rows=inserted_rows,
                duplicate_rows=duplicate_rows,
                invalid_rows=invalid_rows,
                file_size_bytes=len(csv_bytes),
                status="processed",
                notes=f"Ingesta directa en BD (sep='{delimiter}'). Total={total_rows}, Cargadas={inserted_rows}, Duplicadas={duplicate_rows}, Inválidas={invalid_rows}.",
            )
            db.add(db_record)
            db.commit()
            db.refresh(db_record)
        except Exception:
            db.rollback()
            logger.exception("Error interno al persistir carga CSV '%s' en la base de datos.", clean_filename)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Error interno al almacenar los registros en la base de datos. Consulte los registros de auditoría del servidor.",
            )

        total_db_rows = db.query(Prediction).count()
        trainable_db_rows = db.query(Prediction).filter(Prediction.actual_class.isnot(None)).count()

    message = (
        f"Se enviaron {total_rows} filas para carga: "
        f"Se cargaron exitosamente {inserted_rows} filas, "
        f"{duplicate_rows} filas no fueron cargadas por duplicidad, "
        f"{invalid_rows} filas eran inválidas."
    )

    logger.info(f"Ingesta CSV '{clean_filename}' completada -> {message} (Total BD: {total_db_rows}, Entrenables: {trainable_db_rows})")

    return {
        "status": "success",
        "filename": clean_filename,
        "dataset_id": db_record.id,
        "total_rows": total_rows,
        "rows_ingested": inserted_rows,
        "inserted_rows": inserted_rows,
        "duplicate_rows": duplicate_rows,
        "invalid_rows": invalid_rows,
        "total_db_rows": total_db_rows,
        "trainable_db_rows": trainable_db_rows,
        "message": message,
        "sample_errors": sample_errors,
    }
