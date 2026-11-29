from airflow.decorators import dag, task
from airflow.providers.trino.hooks.trino import TrinoHook
from airflow.sensors.base import PokeReturnValue
from pendulum import datetime

import difflib
import json
import math
import re
import time
import unicodedata
from collections import defaultdict
from datetime import datetime as py_datetime, timezone

import requests

TRINO_CONN_ID = "trino_default"
DAG_ID = "route_analytics_staged_pipeline"
TOLL_MATCH_RADIUS_M = 1500.0
ANTT_BASE_URL = "https://calculadorafrete.antt.gov.br/"
ANTT_AXLES = 9
ANTT_TIPO_CARGA = 1
ANTT_CARGA_LOTACAO = "true"
ANTT_ALTO_DESEMPENHO = "false"
ANTT_RETORNO_VAZIO = "false"
ANTT_PAYLOAD_T = 32.0


def run_sql(conn_id: str, sql: str) -> None:
    hook = TrinoHook(trino_conn_id=conn_id)
    with hook.get_conn() as conn:
        cur = conn.cursor()
        for stmt in [s.strip() for s in sql.split(";") if s.strip()]:
            cur.execute(stmt)


def fetch_rows(conn_id: str, sql: str):
    hook = TrinoHook(trino_conn_id=conn_id)
    with hook.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(sql)
        return cur.fetchall()


def _norm_text(v: str) -> str:
    if v is None:
        return ""
    s = unicodedata.normalize("NFKD", str(v))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return " ".join(s.strip().lower().split())


def _route_key(mo: str, uo: str, md: str, ud: str):
    return (_norm_text(mo), _norm_text(uo), _norm_text(md), _norm_text(ud))


def _route_key_soft(mo: str, uo: str, md: str, ud: str):
    def compact(v: str) -> str:
        s = _norm_text(v)
        s = re.sub(r"[^a-z0-9]+", " ", s)
        return " ".join(s.split())
    return (compact(mo), compact(uo), compact(md), compact(ud))


def _similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


def _pick_best_route_match(mo: str, uo: str, md: str, ud: str, exact_index: dict, soft_buckets: dict):
    exact = exact_index.get(_route_key(mo, uo, md, ud))
    if exact is not None:
        return exact
    candidates = soft_buckets.get((_norm_text(uo), _norm_text(ud)), [])
    if not candidates:
        return None
    mo_soft, _, md_soft, _ = _route_key_soft(mo, uo, md, ud)
    scored = []
    for candidate in candidates:
        c_mo, c_md = candidate["soft_origin"], candidate["soft_dest"]
        score = (_similarity(mo_soft, c_mo) + _similarity(md_soft, c_md)) / 2.0
        scored.append((score, candidate))
    scored.sort(key=lambda x: x[0], reverse=True)
    if scored and scored[0][0] >= 0.72:
        return scored[0][1]
    return None


def _sql_str(v):
    if v is None:
        return "NULL"
    return "'" + str(v).replace("'", "''") + "'"


def _sql_date(v):
    if v is None:
        return "CAST(NULL AS DATE)"
    return f"DATE '{str(v)}'"


def _sql_timestamptz(v):
    if v is None:
        return "CAST(NULL AS TIMESTAMP(6) WITH TIME ZONE)"
    s = str(v).replace(" ", "T")
    if s.endswith("+00:00"):
        return f"from_iso8601_timestamp('{s}')"
    if s.endswith("UTC"):
        s = s[:-3].strip() + "Z"
        return f"from_iso8601_timestamp('{s}')"
    if s.endswith("Z"):
        return f"from_iso8601_timestamp('{s}')"
    return f"from_iso8601_timestamp('{s}Z')"


def _sql_num(v):
    if v is None:
        return "CAST(NULL AS DOUBLE)"
    if isinstance(v, bool):
        return "true" if v else "false"
    return f"CAST({float(v)} AS DOUBLE)"


def _sql_int(v):
    if v is None:
        return "CAST(NULL AS INTEGER)"
    return str(int(v))


def _haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _parse_geojson_coords(geojson_text: str):
    try:
        payload = json.loads(geojson_text)
        if isinstance(payload, dict) and payload.get("type") == "LineString":
            return payload.get("coordinates", [])
        if isinstance(payload, list):
            return payload
    except Exception:
        return []
    return []


def _find_token(html: str) -> str:
    m = re.search(r'name="__RequestVerificationToken"\s+type="hidden"\s+value="([^"]+)"', html)
    if not m:
        raise RuntimeError("anti-forgery token not found")
    return m.group(1)


def _extract_first(pattern: str, text: str):
    m = re.search(pattern, text, re.S | re.I)
    return m.group(1).strip() if m else None


def _parse_brl_number(v):
    if v is None:
        return None
    s = str(v).strip().replace("R$", "").replace(" ", "")
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except Exception:
        return None


def _create_table_and_insert(conn_id: str, create_sql: str, insert_prefix: str, rows_sql: list[str], chunk_size: int = 150):
    run_sql(conn_id, create_sql)
    if not rows_sql:
        return
    hook = TrinoHook(trino_conn_id=conn_id)
    with hook.get_conn() as conn:
        cur = conn.cursor()
        for i in range(0, len(rows_sql), chunk_size):
            cur.execute(insert_prefix + ",".join(rows_sql[i : i + chunk_size]))


@dag(
    dag_id=DAG_ID,
    start_date=datetime(2026, 4, 22),
    schedule=None,
    catchup=False,
    tags=["routes", "staged", "iceberg", "on-demand"],
)
def route_analytics_staged_pipeline():
    @task.sensor(poke_interval=60, timeout=60 * 60, mode="reschedule")
    def sense_upstream_ready(conn_id: str = TRINO_CONN_ID):
        sql = """
        SELECT
          (SELECT max(cast(datestr as date))
             FROM iceberg.oidw.curated_conab_frete_latest
            WHERE conab_km IS NOT NULL AND conab_r_t IS NOT NULL) AS conab_datestr,
          (SELECT count(*) FROM iceberg.oidw.curated_ibge_municipios) AS ibge_rows,
          (SELECT count(*) FROM iceberg.oidw.dim_logistic_node) AS logistic_node_rows,
          (SELECT max(geometry_updated_at)
             FROM iceberg.oidw.analytics_route_geometry_daily
            WHERE geometry_status = 'ok') AS geometry_updated_at,
          (SELECT count(*)
             FROM iceberg.oidw.analytics_route_geometry_daily
            WHERE geometry_status = 'ok') AS geometry_ok_rows,
          (SELECT max(updated_at)
             FROM iceberg.oidw.dim_toll_plaza
            WHERE price_base_brl IS NOT NULL AND price_base_brl > 0) AS toll_dim_updated_at,
          (SELECT count(*)
             FROM iceberg.oidw.dim_toll_plaza
            WHERE price_base_brl IS NOT NULL AND price_base_brl > 0) AS toll_dim_rows,
          (SELECT max(updated_at)
             FROM iceberg.oidw.curated_diesel_price_latest_by_uf) AS diesel_updated_at,
          (SELECT count(*)
             FROM iceberg.oidw.curated_diesel_price_latest_by_uf) AS diesel_rows
        """
        rows = fetch_rows(conn_id, sql)
        (
            conab_datestr,
            ibge_rows,
            logistic_node_rows,
            geometry_updated_at,
            geometry_ok_rows,
            toll_dim_updated_at,
            toll_dim_rows,
            diesel_updated_at,
            diesel_rows,
        ) = rows[0]
        ready = all(
            [
                conab_datestr is not None,
                int(ibge_rows or 0) > 0,
                int(logistic_node_rows or 0) > 0,
                geometry_updated_at is not None,
                int(geometry_ok_rows or 0) > 0,
                toll_dim_updated_at is not None,
                int(toll_dim_rows or 0) > 0,
                diesel_updated_at is not None,
                int(diesel_rows or 0) > 0,
            ]
        )
        if ready:
            return PokeReturnValue(
                is_done=True,
                xcom_value={
                    "conab_datestr": str(conab_datestr),
                    "geometry_updated_at": str(geometry_updated_at),
                    "toll_dim_updated_at": str(toll_dim_updated_at),
                    "diesel_updated_at": str(diesel_updated_at),
                },
            )
        return PokeReturnValue(is_done=False, xcom_value=None)

    @task
    def stage_0_universe(conn_id: str = TRINO_CONN_ID):
        sql = """
        DROP TABLE IF EXISTS iceberg.oidw.tmp_route_stage_0_universe;
        CREATE TABLE IF NOT EXISTS iceberg.oidw.tmp_route_stage_0_universe
        WITH (format='PARQUET', partitioning=ARRAY['datestr']) AS
        WITH base AS (
          SELECT
            cast(r.datestr as date) as datestr,
            r.municipio_origem, r.uf_origem,
            r.municipio_destino, r.uf_destino,
            r.conab_km as conab_km,
            r.conab_r_t as conab_r_t,
            r.conab_r_tkm as conab_r_tkm,
            mo.municipio_id as origin_municipio_ibge,
            md.municipio_id as dest_municipio_ibge
          FROM iceberg.oidw.curated_conab_frete_latest r
          LEFT JOIN iceberg.oidw.curated_ibge_municipios mo
            ON upper(trim(mo.municipio_nome)) = upper(trim(regexp_replace(r.municipio_origem,'-..$','')))
           AND upper(trim(mo.uf_sigla))=upper(trim(r.uf_origem))
          LEFT JOIN iceberg.oidw.curated_ibge_municipios md
            ON upper(trim(md.municipio_nome)) = upper(trim(regexp_replace(r.municipio_destino,'-..$','')))
           AND upper(trim(md.uf_sigla))=upper(trim(r.uf_destino))
        ), with_nodes AS (
          SELECT b.*, dn.node_code as dest_node_code, dn.node_type as dest_node_type
          FROM base b
          LEFT JOIN iceberg.oidw.dim_logistic_node dn
            ON b.dest_municipio_ibge = dn.municipio_id_ibge
          WHERE dn.node_code IS NOT NULL
        )
        SELECT *,
          CASE WHEN origin_municipio_ibge IS NOT NULL AND dest_municipio_ibge IS NOT NULL
               THEN 'matched' ELSE 'partial_or_unmatched' END as quality_status
        FROM with_nodes;
        """
        run_sql(conn_id, sql)

    @task
    def rebuild_stage_1_osrm(conn_id: str = TRINO_CONN_ID):
        baseline = fetch_rows(
            conn_id,
            """
            WITH monthly AS (
              SELECT datestr, municipio_origem, uf_origem, municipio_destino, uf_destino,
                     dest_node_code, dest_node_type, origin_municipio_ibge, dest_municipio_ibge,
                     avg(conab_km) conab_km, avg(conab_r_t) conab_r_t, avg(conab_r_tkm) conab_r_tkm
              FROM iceberg.oidw.tmp_route_stage_0_universe
              WHERE uf_origem IN ('MT','MS','GO','DF')
                AND quality_status='matched'
                AND conab_km IS NOT NULL AND conab_r_t IS NOT NULL
              GROUP BY 1,2,3,4,5,6,7,8,9
            ), latest AS (
              SELECT *, row_number() OVER (
                PARTITION BY municipio_origem, uf_origem, municipio_destino, uf_destino, dest_node_code
                ORDER BY datestr DESC
              ) rn
              FROM monthly
            )
            SELECT datestr, municipio_origem, uf_origem, municipio_destino, uf_destino,
                   dest_node_code, dest_node_type, origin_municipio_ibge, dest_municipio_ibge,
                   conab_km, conab_r_t, conab_r_tkm
            FROM latest
            WHERE rn = 1
            """,
        )
        geoms = fetch_rows(
            conn_id,
            """
            SELECT municipio_origem, uf_origem, municipio_destino, uf_destino,
                   osrm_distance_km, osrm_duration_h, geometry_status, geometry_error, source_url, geometry_updated_at
            FROM iceberg.oidw.analytics_route_geometry_daily
            """,
        )

        geom_index = {}
        soft_buckets = defaultdict(list)
        for mo, uo, md, ud, dist_km, duration_h, status, err, source_url, updated_at in geoms:
            candidate = {
                "mo": mo,
                "uo": uo,
                "md": md,
                "ud": ud,
                "dist_km": dist_km,
                "duration_h": duration_h,
                "status": status,
                "err": err,
                "source_url": source_url,
                "updated_at": updated_at,
                "soft_origin": _route_key_soft(mo, uo, md, ud)[0],
                "soft_dest": _route_key_soft(mo, uo, md, ud)[2],
            }
            key = _route_key(mo, uo, md, ud)
            prev = geom_index.get(key)
            if prev is None or (updated_at is not None and prev["updated_at"] is not None and updated_at > prev["updated_at"]):
                geom_index[key] = candidate
            soft_buckets[(_norm_text(uo), _norm_text(ud))].append(candidate)

        row_sql = []
        for row in baseline:
            datestr, mo, uo, md, ud, dest_code, dest_type, origin_ibge, dest_ibge, conab_km, conab_r_t, conab_r_tkm = row
            g = _pick_best_route_match(mo, uo, md, ud, geom_index, soft_buckets)
            if g:
                osrm_km, duration_h, status, err, source_url, updated_at = g["dist_km"], g["duration_h"], g["status"], g["err"], g["source_url"], g["updated_at"]
                status = status or "pending"
            else:
                osrm_km, duration_h, status, err, source_url, updated_at = None, None, "missing_geometry", "No geometry match in analytics_route_geometry_daily", None, None
            row_sql.append(
                "(" + ",".join([
                    _sql_date(datestr), _sql_str(mo), _sql_str(uo), _sql_str(md), _sql_str(ud),
                    _sql_str(dest_code), _sql_str(dest_type), _sql_str(origin_ibge), _sql_str(dest_ibge),
                    _sql_num(conab_km), _sql_num(conab_r_t), _sql_num(conab_r_tkm),
                    _sql_num(osrm_km), _sql_num(duration_h), _sql_str(status), _sql_str(err), _sql_str(source_url), _sql_timestamptz(updated_at)
                ]) + ")"
            )

        create_sql = """
        DROP TABLE IF EXISTS iceberg.oidw.stg_route_osrm;
        CREATE TABLE iceberg.oidw.stg_route_osrm (
          datestr date,
          municipio_origem varchar,
          uf_origem varchar,
          municipio_destino varchar,
          uf_destino varchar,
          dest_node_code varchar,
          dest_node_type varchar,
          origin_municipio_ibge varchar,
          dest_municipio_ibge varchar,
          conab_km double,
          conab_r_t double,
          conab_r_tkm double,
          osrm_km double,
          osrm_duration_h double,
          osrm_status varchar,
          osrm_error varchar,
          osrm_route_url varchar,
          osrm_updated_at timestamp(6) with time zone
        ) WITH (format='PARQUET', partitioning=ARRAY['datestr'])
        """
        insert_prefix = "INSERT INTO iceberg.oidw.stg_route_osrm VALUES "
        _create_table_and_insert(conn_id, create_sql, insert_prefix, row_sql)

    @task
    def stage_1_osrm_tmp(conn_id: str = TRINO_CONN_ID):
        sql = """
        DROP TABLE IF EXISTS iceberg.oidw.tmp_route_stage_1_osrm;
        CREATE TABLE IF NOT EXISTS iceberg.oidw.tmp_route_stage_1_osrm
        WITH (format='PARQUET', partitioning=ARRAY['datestr']) AS
        SELECT *
        FROM iceberg.oidw.stg_route_osrm;
        """
        run_sql(conn_id, sql)

    @task
    def rebuild_stage_2_tolls(conn_id: str = TRINO_CONN_ID):
        routes = fetch_rows(
            conn_id,
            """
            SELECT datestr, municipio_origem, uf_origem, municipio_destino, uf_destino,
                   dest_node_code, dest_node_type, origin_municipio_ibge, dest_municipio_ibge,
                   conab_km, conab_r_t, conab_r_tkm, osrm_km, osrm_duration_h,
                   osrm_status, osrm_error, osrm_route_url, osrm_updated_at
            FROM iceberg.oidw.stg_route_osrm
            """,
        )
        geoms = fetch_rows(
            conn_id,
            """
            SELECT municipio_origem, uf_origem, municipio_destino, uf_destino, geometry_geojson
            FROM iceberg.oidw.analytics_route_geometry_daily
            WHERE geometry_status = 'ok'
            """,
        )
        plazas = fetch_rows(
            conn_id,
            """
            SELECT toll_key, latitude, longitude, price_base_brl
            FROM (
              SELECT coalesce(mapeia_toll_id, antt_praca_id, plaza_id) as toll_key,
                     avg(latitude) as latitude,
                     avg(longitude) as longitude,
                     max(price_base_brl) as price_base_brl
              FROM iceberg.oidw.dim_toll_plaza
              WHERE latitude IS NOT NULL
                AND longitude IS NOT NULL
                AND price_base_brl IS NOT NULL
                AND price_base_brl > 0
              GROUP BY 1
            ) p
            """,
        )
        axle_rows = fetch_rows(
            conn_id,
            """
            SELECT multiplier
            FROM iceberg.oidw.ref_axle_multiplier
            WHERE is_active = true AND eixos = 9
            """,
        )
        axle_multiplier = float(axle_rows[0][0]) if axle_rows else 4.5

        geom_index = {}
        soft_buckets = defaultdict(list)
        for mo, uo, md, ud, geojson in geoms:
            candidate = {
                "coords": _parse_geojson_coords(geojson),
                "soft_origin": _route_key_soft(mo, uo, md, ud)[0],
                "soft_dest": _route_key_soft(mo, uo, md, ud)[2],
            }
            geom_index[_route_key(mo, uo, md, ud)] = candidate
            soft_buckets[(_norm_text(uo), _norm_text(ud))].append(candidate)

        row_sql = []
        for row in routes:
            (
                datestr, mo, uo, md, ud, dest_code, dest_type, origin_ibge, dest_ibge,
                conab_km, conab_r_t, conab_r_tkm, osrm_km, duration_h,
                osrm_status, osrm_error, osrm_route_url, _osrm_updated_at,
            ) = row
            geom_match = _pick_best_route_match(mo, uo, md, ud, geom_index, soft_buckets)
            coords = geom_match["coords"] if geom_match else []
            toll_base = 0.0
            toll_count = 0
            status = "ok"
            err = None

            if not coords:
                status = "missing_geometry"
                err = "No route geometry available for toll matching"
            else:
                for _plaza_id, lat, lon, price in plazas:
                    min_d = min(_haversine_m(lat, lon, c[1], c[0]) for c in coords)
                    if min_d <= TOLL_MATCH_RADIUS_M:
                        toll_base += float(price)
                        toll_count += 1

            toll_base = round(toll_base, 4)
            toll_axle = round(toll_base * axle_multiplier, 4)
            row_sql.append(
                "(" + ",".join([
                    _sql_date(datestr), _sql_str(mo), _sql_str(uo), _sql_str(md), _sql_str(ud),
                    _sql_str(dest_code), _sql_str(dest_type), _sql_str(origin_ibge), _sql_str(dest_ibge),
                    _sql_num(conab_km), _sql_num(conab_r_t), _sql_num(conab_r_tkm),
                    _sql_num(osrm_km), _sql_num(duration_h), _sql_str(osrm_status), _sql_str(osrm_error), _sql_str(osrm_route_url),
                    _sql_num(toll_base), _sql_num(toll_axle), _sql_int(toll_count), _sql_str(status), _sql_str(err), _sql_timestamptz(py_datetime.now(timezone.utc))
                ]) + ")"
            )

        create_sql = """
        DROP TABLE IF EXISTS iceberg.oidw.stg_route_tolls;
        CREATE TABLE iceberg.oidw.stg_route_tolls (
          datestr date,
          municipio_origem varchar,
          uf_origem varchar,
          municipio_destino varchar,
          uf_destino varchar,
          dest_node_code varchar,
          dest_node_type varchar,
          origin_municipio_ibge varchar,
          dest_municipio_ibge varchar,
          conab_km double,
          conab_r_t double,
          conab_r_tkm double,
          osrm_km double,
          osrm_duration_h double,
          osrm_status varchar,
          osrm_error varchar,
          osrm_route_url varchar,
          toll_base_trip_brl double,
          toll_axle_trip_brl double,
          toll_count integer,
          tolls_status varchar,
          tolls_error varchar,
          tolls_updated_at timestamp(6) with time zone
        ) WITH (format='PARQUET', partitioning=ARRAY['datestr'])
        """
        insert_prefix = "INSERT INTO iceberg.oidw.stg_route_tolls VALUES "
        _create_table_and_insert(conn_id, create_sql, insert_prefix, row_sql)

    @task
    def stage_2_tolls_tmp(conn_id: str = TRINO_CONN_ID):
        sql = """
        DROP TABLE IF EXISTS iceberg.oidw.tmp_route_stage_2_tolls;
        CREATE TABLE IF NOT EXISTS iceberg.oidw.tmp_route_stage_2_tolls AS
        WITH axle AS (
          SELECT eixos, multiplier
          FROM iceberg.oidw.ref_axle_multiplier
          WHERE is_active = true
        )
        SELECT s1.*,
               t.toll_base_trip_brl,
               coalesce(a.multiplier, 4.5) as axle_multiplier,
               CAST(9 AS integer) as axle_count_assumption,
               t.toll_base_trip_brl * coalesce(a.multiplier, 4.5) as toll_axle_trip_brl,
               t.toll_count,
               coalesce(t.tolls_status, 'pending') as tolls_status,
               t.tolls_error,
               t.tolls_updated_at
        FROM iceberg.oidw.tmp_route_stage_1_osrm s1
        LEFT JOIN iceberg.oidw.stg_route_tolls t
          ON s1.origin_municipio_ibge=t.origin_municipio_ibge
         AND s1.dest_municipio_ibge=t.dest_municipio_ibge
         AND s1.dest_node_code=t.dest_node_code
        LEFT JOIN axle a
          ON a.eixos = 9;
        """
        run_sql(conn_id, sql)

    @task
    def stage_3_fuel_tmp(conn_id: str = TRINO_CONN_ID):
        sql = """
        DROP TABLE IF EXISTS iceberg.oidw.tmp_route_stage_3_fuel;
        CREATE TABLE IF NOT EXISTS iceberg.oidw.tmp_route_stage_3_fuel AS
        WITH diesel_latest AS (
          SELECT uf as estado_sigla,
                 diesel_brl_l
          FROM iceberg.oidw.curated_diesel_price_latest_by_uf
        ), b AS (
          SELECT t.*,
                 do.diesel_brl_l as diesel_origin_brl_l,
                 dd.diesel_brl_l as diesel_dest_brl_l,
                 (coalesce(do.diesel_brl_l, dd.diesel_brl_l) + coalesce(dd.diesel_brl_l, do.diesel_brl_l))/2.0 as diesel_corridor_brl_l,
                 CAST(2.2 AS double) as km_per_l_assumption
          FROM iceberg.oidw.tmp_route_stage_2_tolls t
          LEFT JOIN diesel_latest do ON t.uf_origem = do.estado_sigla
          LEFT JOIN diesel_latest dd ON t.uf_destino = dd.estado_sigla
        )
        SELECT b.*,
               CASE WHEN osrm_km IS NOT NULL AND diesel_corridor_brl_l IS NOT NULL
                    THEN (osrm_km / km_per_l_assumption) * diesel_corridor_brl_l ELSE NULL END as fuel_trip_brl,
               CASE WHEN osrm_km IS NOT NULL AND diesel_corridor_brl_l IS NOT NULL
                    THEN ((osrm_km / km_per_l_assumption) * diesel_corridor_brl_l) / osrm_km ELSE NULL END as fuel_r_km,
               CURRENT_TIMESTAMP as fuel_updated_at
        FROM b;
        """
        run_sql(conn_id, sql)

    @task
    def rebuild_stage_4_antt(conn_id: str = TRINO_CONN_ID):
        stage3_rows = fetch_rows(
            conn_id,
            """
            SELECT datestr, municipio_origem, uf_origem, municipio_destino, uf_destino,
                   dest_node_code, dest_node_type, origin_municipio_ibge, dest_municipio_ibge,
                   conab_km, conab_r_t, conab_r_tkm,
                   osrm_km, osrm_duration_h, osrm_status, osrm_error, osrm_route_url,
                   toll_base_trip_brl, toll_axle_trip_brl, toll_count, tolls_status, tolls_error,
                   diesel_origin_brl_l, diesel_dest_brl_l, diesel_corridor_brl_l,
                   km_per_l_assumption, fuel_trip_brl, fuel_r_km
            FROM iceberg.oidw.tmp_route_stage_3_fuel
            """,
        )

        session = requests.Session()
        headers = {"User-Agent": "Mozilla/5.0"}
        token = None
        token_error = None
        try:
            r0 = session.get(ANTT_BASE_URL, timeout=30, headers=headers)
            r0.raise_for_status()
            token = _find_token(r0.text)
        except Exception as e:
            token_error = str(e)

        cache = {}
        row_sql = []
        for row in stage3_rows:
            (
                datestr, mo, uo, md, ud, dest_code, dest_type, origin_ibge, dest_ibge,
                conab_km, conab_r_t, conab_r_tkm,
                osrm_km, duration_h, osrm_status, osrm_error, osrm_route_url,
                toll_base_trip_brl, toll_axle_trip_brl, toll_count, tolls_status, tolls_error,
                diesel_origin_brl_l, diesel_dest_brl_l, diesel_corridor_brl_l,
                km_per_l_assumption, fuel_trip_brl, fuel_r_km,
            ) = row

            antt_floor_trip = None
            antt_floor_r_t = None
            antt_status = "pending"
            antt_error = None
            updated_at = py_datetime.now(timezone.utc)

            if osrm_km is None:
                antt_status = "missing_distance"
                antt_error = "OSRM distance is null"
            elif token_error:
                antt_status = "error"
                antt_error = f"ANTT bootstrap failed: {token_error}"
            else:
                distance_key = int(round(float(osrm_km)))
                if distance_key not in cache:
                    try:
                        form = {
                            "__RequestVerificationToken": token,
                            "Filtro.IdTipoCarga": str(ANTT_TIPO_CARGA),
                            "Filtro.NumeroEixos": str(ANTT_AXLES),
                            "Filtro.Distancia": str(distance_key),
                            "Filtro.CargaLotacao": ANTT_CARGA_LOTACAO,
                            "Filtro.AltoDesempenho": ANTT_ALTO_DESEMPENHO,
                            "Filtro.RetornoVazio": ANTT_RETORNO_VAZIO,
                        }
                        r1 = session.post(
                            ANTT_BASE_URL,
                            data=form,
                            timeout=30,
                            headers={**headers, "X-Requested-With": "XMLHttpRequest"},
                        )
                        r1.raise_for_status()
                        html = r1.text
                        valor = _parse_brl_number(_extract_first(r'<div class="col-xs-12 valorFrete">\s*([^<]+)\s*</div>', html))
                        cache[distance_key] = {"valor": valor, "error": None}
                        time.sleep(0.35)
                    except Exception as e:
                        cache[distance_key] = {"valor": None, "error": str(e)}

                cached = cache[distance_key]
                if cached["valor"] is None:
                    antt_status = "error"
                    antt_error = cached["error"] or "ANTT returned no value"
                else:
                    antt_floor_trip = round(float(cached["valor"]), 6)
                    antt_floor_r_t = round(antt_floor_trip / ANTT_PAYLOAD_T, 6)
                    antt_status = "ok"

            row_sql.append(
                "(" + ",".join([
                    _sql_date(datestr), _sql_str(mo), _sql_str(uo), _sql_str(md), _sql_str(ud),
                    _sql_str(dest_code), _sql_str(dest_type), _sql_str(origin_ibge), _sql_str(dest_ibge),
                    _sql_num(conab_km), _sql_num(conab_r_t), _sql_num(conab_r_tkm),
                    _sql_num(osrm_km), _sql_num(duration_h), _sql_str(osrm_status), _sql_str(osrm_error), _sql_str(osrm_route_url),
                    _sql_num(toll_base_trip_brl), _sql_num(toll_axle_trip_brl), _sql_int(toll_count), _sql_str(tolls_status), _sql_str(tolls_error),
                    _sql_num(diesel_origin_brl_l), _sql_num(diesel_dest_brl_l), _sql_num(diesel_corridor_brl_l),
                    _sql_num(km_per_l_assumption), _sql_num(fuel_trip_brl), _sql_num(fuel_r_km),
                    _sql_num(antt_floor_r_t), _sql_num(antt_floor_trip), _sql_str(antt_status), _sql_str(antt_error), _sql_timestamptz(updated_at)
                ]) + ")"
            )

        create_sql = """
        DROP TABLE IF EXISTS iceberg.oidw.stg_route_antt_floor;
        CREATE TABLE iceberg.oidw.stg_route_antt_floor (
          datestr date,
          municipio_origem varchar,
          uf_origem varchar,
          municipio_destino varchar,
          uf_destino varchar,
          dest_node_code varchar,
          dest_node_type varchar,
          origin_municipio_ibge varchar,
          dest_municipio_ibge varchar,
          conab_km double,
          conab_r_t double,
          conab_r_tkm double,
          osrm_km double,
          osrm_duration_h double,
          osrm_status varchar,
          osrm_error varchar,
          osrm_route_url varchar,
          toll_base_trip_brl double,
          toll_axle_trip_brl double,
          toll_count integer,
          tolls_status varchar,
          tolls_error varchar,
          diesel_origin_brl_l double,
          diesel_dest_brl_l double,
          diesel_corridor_brl_l double,
          km_per_l_assumption double,
          fuel_trip_brl double,
          fuel_r_km double,
          antt_floor_r_t double,
          antt_floor_trip_brl_32t double,
          antt_status varchar,
          antt_error varchar,
          antt_updated_at timestamp(6) with time zone
        ) WITH (format='PARQUET', partitioning=ARRAY['datestr'])
        """
        insert_prefix = "INSERT INTO iceberg.oidw.stg_route_antt_floor VALUES "
        _create_table_and_insert(conn_id, create_sql, insert_prefix, row_sql)

    @task
    def stage_4_antt_tmp(conn_id: str = TRINO_CONN_ID):
        sql = """
        DROP TABLE IF EXISTS iceberg.oidw.tmp_route_stage_4_antt;
        CREATE TABLE IF NOT EXISTS iceberg.oidw.tmp_route_stage_4_antt AS
        SELECT s3.*,
               a.antt_floor_r_t,
               a.antt_floor_trip_brl_32t,
               coalesce(a.antt_status, 'pending') as antt_status,
               a.antt_error,
               a.antt_updated_at
        FROM iceberg.oidw.tmp_route_stage_3_fuel s3
        LEFT JOIN iceberg.oidw.stg_route_antt_floor a
          ON s3.origin_municipio_ibge=a.origin_municipio_ibge
         AND s3.dest_municipio_ibge=a.dest_municipio_ibge
         AND s3.dest_node_code=a.dest_node_code;
        """
        run_sql(conn_id, sql)

    @task
    def stage_5_metrics_base_tmp(conn_id: str = TRINO_CONN_ID):
        sql = """
        DROP TABLE IF EXISTS iceberg.oidw.tmp_route_stage_5_metrics_base;
        CREATE TABLE IF NOT EXISTS iceberg.oidw.tmp_route_stage_5_metrics_base AS
        SELECT s4.*, CAST(32.0 AS double) as payload_t_assumption,
               CASE WHEN fuel_trip_brl IS NOT NULL AND toll_axle_trip_brl IS NOT NULL
                    THEN (fuel_trip_brl + toll_axle_trip_brl)/32.0 ELSE NULL END as osrm_base_r_t,
               CASE WHEN osrm_km IS NOT NULL AND fuel_trip_brl IS NOT NULL AND toll_axle_trip_brl IS NOT NULL
                    THEN ((fuel_trip_brl + toll_axle_trip_brl)/32.0)/osrm_km ELSE NULL END as osrm_base_r_tkm,
               CASE WHEN conab_r_t IS NOT NULL AND antt_floor_r_t IS NOT NULL
                    THEN conab_r_t - antt_floor_r_t ELSE NULL END as gap_conab_vs_antt_r_t
        FROM iceberg.oidw.tmp_route_stage_4_antt s4;
        """
        run_sql(conn_id, sql)

    @task
    def stage_6_calibration_tmp(conn_id: str = TRINO_CONN_ID):
        sql = """
        DROP TABLE IF EXISTS iceberg.oidw.tmp_route_stage_6_calibration;
        CREATE TABLE IF NOT EXISTS iceberg.oidw.tmp_route_stage_6_calibration AS
        WITH b AS (
          SELECT *,
                 CASE WHEN osrm_km < 800 THEN 'short'
                      WHEN osrm_km < 1600 THEN 'medium'
                      ELSE 'long' END as distance_band,
                 CASE WHEN osrm_base_r_t IS NOT NULL AND osrm_base_r_t > 0
                      THEN conab_r_t / osrm_base_r_t ELSE NULL END as factor_candidate
          FROM iceberg.oidw.tmp_route_stage_5_metrics_base
        ),
        f_uf_dest_band AS (
          SELECT uf_origem, dest_node_code, distance_band,
                 approx_percentile(factor_candidate, 0.5) as factor_applied,
                 count_if(factor_candidate IS NOT NULL) as n_factor
          FROM b
          GROUP BY 1,2,3
        ),
        f_dest_band AS (
          SELECT dest_node_code, distance_band,
                 approx_percentile(factor_candidate, 0.5) as factor_applied,
                 count_if(factor_candidate IS NOT NULL) as n_factor
          FROM b
          GROUP BY 1,2
        ),
        f_dest AS (
          SELECT dest_node_code,
                 approx_percentile(factor_candidate, 0.5) as factor_applied,
                 count_if(factor_candidate IS NOT NULL) as n_factor
          FROM b
          GROUP BY 1
        ),
        f_global AS (
          SELECT approx_percentile(factor_candidate, 0.5) as factor_applied,
                 count_if(factor_candidate IS NOT NULL) as n_factor
          FROM b
        )
        SELECT b.*,
               CASE
                 WHEN f1.n_factor >= 2 THEN f1.factor_applied
                 WHEN f2.n_factor IS NOT NULL THEN f2.factor_applied
                 WHEN f3.n_factor IS NOT NULL THEN f3.factor_applied
                 ELSE fg.factor_applied
               END as factor_applied,
               CASE
                 WHEN f1.n_factor >= 2 THEN f1.n_factor
                 WHEN f2.n_factor IS NOT NULL THEN f2.n_factor
                 WHEN f3.n_factor IS NOT NULL THEN f3.n_factor
                 ELSE fg.n_factor
               END as n_factor,
               CASE
                 WHEN f1.n_factor >= 2 THEN 'uf_dest_band'
                 WHEN f2.n_factor IS NOT NULL THEN 'dest_band'
                 WHEN f3.n_factor IS NOT NULL THEN 'dest'
                 ELSE 'global'
               END as factor_level
        FROM b
        LEFT JOIN f_uf_dest_band f1
          ON b.uf_origem = f1.uf_origem
         AND b.dest_node_code = f1.dest_node_code
         AND b.distance_band = f1.distance_band
        LEFT JOIN f_dest_band f2
          ON b.dest_node_code = f2.dest_node_code
         AND b.distance_band = f2.distance_band
        LEFT JOIN f_dest f3
          ON b.dest_node_code = f3.dest_node_code
        CROSS JOIN f_global fg;
        """
        run_sql(conn_id, sql)

    @task
    def stage_7_final_incremental(conn_id: str = TRINO_CONN_ID):
        sql = """
        DROP TABLE IF EXISTS iceberg.oidw.analytics_route_cost_daily;

        CREATE TABLE iceberg.oidw.analytics_route_cost_daily
        WITH (format='PARQUET', partitioning=ARRAY['datestr']) AS
        SELECT c.datestr, c.municipio_origem, c.uf_origem, c.municipio_destino, c.uf_destino,
               c.dest_node_code, c.dest_node_type, c.origin_municipio_ibge, c.dest_municipio_ibge,
               c.conab_km, c.conab_r_t, c.conab_r_tkm, c.osrm_km, c.osrm_duration_h,
               c.osrm_status, c.osrm_error, c.osrm_route_url,
               c.toll_base_trip_brl, c.toll_axle_trip_brl, c.toll_count, c.tolls_status, c.tolls_error,
               c.diesel_origin_brl_l, c.diesel_dest_brl_l, c.diesel_corridor_brl_l,
               c.km_per_l_assumption, c.fuel_trip_brl, c.fuel_r_km,
               c.antt_floor_r_t, c.antt_floor_trip_brl_32t, c.antt_status, c.antt_error,
               c.payload_t_assumption, c.osrm_base_r_t, c.osrm_base_r_tkm, c.gap_conab_vs_antt_r_t,
               c.distance_band, c.factor_candidate, c.factor_applied, c.n_factor, c.factor_level,
               CASE WHEN c.osrm_base_r_t IS NOT NULL AND c.factor_applied IS NOT NULL
                    THEN c.osrm_base_r_t*c.factor_applied ELSE NULL END as osrm_cal_r_t,
               CASE WHEN c.osrm_base_r_tkm IS NOT NULL AND c.factor_applied IS NOT NULL
                    THEN c.osrm_base_r_tkm*c.factor_applied ELSE NULL END as osrm_cal_r_tkm,
               CASE WHEN c.conab_r_t IS NOT NULL AND c.osrm_base_r_t IS NOT NULL AND c.factor_applied IS NOT NULL
                    THEN (c.osrm_base_r_t*c.factor_applied)-c.conab_r_t ELSE NULL END as gap_vs_conab_r_t,
               CASE WHEN c.conab_r_tkm IS NOT NULL AND c.osrm_base_r_tkm IS NOT NULL AND c.factor_applied IS NOT NULL
                    THEN (c.osrm_base_r_tkm*c.factor_applied)-c.conab_r_tkm ELSE NULL END as gap_vs_conab_r_tkm,
               CASE WHEN c.antt_floor_r_t IS NOT NULL AND c.osrm_base_r_t IS NOT NULL AND c.factor_applied IS NOT NULL
                    THEN (c.osrm_base_r_t*c.factor_applied)-c.antt_floor_r_t ELSE NULL END as gap_vs_antt_floor_r_t,
               'route_model' as model_version,
               'payload32_kmpl2.2_axmult_from_ref_axle_multiplier_hier_cal_v1' as assumption_set,
               CURRENT_TIMESTAMP as analytics_updated_at
        FROM iceberg.oidw.tmp_route_stage_6_calibration c;
        """
        run_sql(conn_id, sql)

    upstream_ready = sense_upstream_ready()
    s0 = stage_0_universe()
    s1b = rebuild_stage_1_osrm()
    s1 = stage_1_osrm_tmp()
    s2b = rebuild_stage_2_tolls()
    s2 = stage_2_tolls_tmp()
    s3 = stage_3_fuel_tmp()
    s4b = rebuild_stage_4_antt()
    s4 = stage_4_antt_tmp()
    s5 = stage_5_metrics_base_tmp()
    s6 = stage_6_calibration_tmp()
    s7 = stage_7_final_incremental()

    upstream_ready >> s0 >> s1b >> s1 >> s2b >> s2 >> s3 >> s4b >> s4 >> s5 >> s6 >> s7


route_analytics_staged_pipeline()
