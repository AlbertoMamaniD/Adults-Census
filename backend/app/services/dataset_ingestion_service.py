import csv
import hashlib
import io
import json
import logging
import math
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.database.models import Prediction, TrainingDataset

logger = logging.getLogger("dataset_ingestion_service")

MAX_DATASET_ROWS = 100_000
MAX_DATASET_COLUMNS = 50
MAX_CATEGORICAL_CARDINALITY = 100
DB_BATCH_SIZE = 1000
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


def _decode_csv_bytes(csv_bytes: bytes) -> str:
    """Decodifica CSV tolerando UTF-8 con/sin BOM y codificación Windows/Latin-1 (Excel Latam)."""
    try:
        return csv_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return csv_bytes.decode("latin-1")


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


def _bulk_insert_predictions(db: Session, rows_to_insert: List[Dict[str, Any]]) -> None:
    """
    Inserción masiva de alto rendimiento:
      - En PostgreSQL/Supabase usa psycopg2.extras.execute_values (multi-row INSERT de 1000 filas por paquete).
      - En SQLite usa bulk_insert_mappings por lotes.
    """
    if not rows_to_insert:
        return

    dialect_name = db.bind.dialect.name if db.bind is not None else "sqlite"
    if dialect_name == "postgresql":
        from psycopg2.extras import execute_values

        raw_conn = db.connection().connection
        sql = (
            "INSERT INTO predictions "
            "(model_version, input_data, predicted_class, actual_class, probability, latency_ms, source, row_hash) "
            "VALUES %s "
            "ON CONFLICT (row_hash) WHERE source = 'csv_upload' AND row_hash IS NOT NULL DO NOTHING"
        )
        tuples = [
            (
                None,
                json.dumps(r["input_data"], ensure_ascii=False),
                None,
                r["actual_class"],
                None,
                None,
                "csv_upload",
                r["row_hash"],
            )
            for r in rows_to_insert
        ]
        with raw_conn.cursor() as cur:
            execute_values(
                cur,
                sql,
                tuples,
                template="(%s, %s::jsonb, %s, %s, %s, %s, %s, %s)",
                page_size=DB_BATCH_SIZE,
            )
    else:
        for start in range(0, len(rows_to_insert), DB_BATCH_SIZE):
            batch = rows_to_insert[start : start + DB_BATCH_SIZE]
            db.bulk_insert_mappings(Prediction, batch)


def ingest_csv_bytes_to_db(csv_bytes: bytes, filename: str, db: Session) -> Dict[str, Any]:
    """
    Lee un CSV completamente en memoria (sin almacenar archivos en disco):
      - Tolera UTF-8 BOM, Latin-1 y separadores ',' / ';' (Excel en español) / tabulador.
      - Valida fila por fila: filas con columnas extra/faltantes o datos inválidos se cuentan
        como inválidas SIN abortar el resto del lote.
      - Compara cada fila válida contra la base de datos por row_hash para evitar duplicados.
      - Inserta únicamente las filas válidas nuevas en la tabla `predictions` con:
        predicted_class = None, actual_class = etiqueta REAL, source = 'csv_upload'.
    """
    if not csv_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo proporcionado está vacío (0 bytes).",
        )

    text_content = _decode_csv_bytes(csv_bytes)
    lines = text_content.splitlines()
    first_non_empty = next((ln for ln in lines if ln.strip()), None)
    if not first_non_empty:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo CSV está vacío.",
        )

    delimiter = _detect_delimiter(first_non_empty)

    try:
        reader = csv.reader(io.StringIO(text_content), delimiter=delimiter)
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

    norm_col_map = {normalize_column_name(c): c for c in raw_headers}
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

    # 2. Comparar hashes candidatos contra todas las filas existentes en la base de datos
    existing_hashes: Set[str] = set()
    candidate_hashes = [c[0] for c in candidates]
    # En SQLite el límite de parámetros es 999; en PostgreSQL soporta lotes de 5000 para reducir roundtrips de red
    dialect_name = db.bind.dialect.name if db.bind is not None else "sqlite"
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
                "probability": None,
                "latency_ms": None,
                "source": "csv_upload",
                "row_hash": row_hash,
            }
        )

    inserted_rows = len(rows_to_insert)

    # 3. Inserción masiva optimizada en la tabla predictions (cero archivos en disco)
    try:
        _bulk_insert_predictions(db, rows_to_insert)

        db_record = TrainingDataset(
            filename=filename,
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
    except Exception as exc:
        db.rollback()
        logger.error(f"Error al persistir carga CSV en la base de datos: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al almacenar los registros en la base de datos: {str(exc)}",
        )

    total_db_rows = db.query(Prediction).count()
    trainable_db_rows = db.query(Prediction).filter(Prediction.actual_class.isnot(None)).count()

    message = (
        f"Se enviaron {total_rows} filas para carga: "
        f"Se cargaron exitosamente {inserted_rows} filas, "
        f"{duplicate_rows} filas no fueron cargadas por duplicidad, "
        f"{invalid_rows} filas eran inválidas."
    )

    logger.info(f"Ingesta CSV '{filename}' completada -> {message} (Total BD: {total_db_rows}, Entrenables: {trainable_db_rows})")

    return {
        "status": "success",
        "filename": filename,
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
