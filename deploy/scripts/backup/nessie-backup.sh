#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="/home/lionswrath/data/backups/nessie"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
TS="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_DIR="$BASE_DIR/$TS"
mkdir -p "$OUT_DIR"
chmod 0777 "$OUT_DIR"

source /home/lionswrath/infra-harpy/deploy/envs/db_pg.env

echo "[nessie-backup] starting at $TS"

PG_DUMP_FILE="$OUT_DIR/nessie_pg_dump_${TS}.dump"
docker exec postgres pg_dump -U "$POSTGRES_USER" -d nessie -Fc > "$PG_DUMP_FILE"

EXPORT_FILE="/data/nessie_export_${TS}.zip"
docker run --rm \
  --network lsio \
  --user 0:0 \
  -v "$OUT_DIR:/data" \
  -e nessie.version.store.type=JDBC \
  -e quarkus.datasource.jdbc.url=jdbc:postgresql://postgres:5432/nessie \
  -e quarkus.datasource.username="$POSTGRES_USER" \
  -e quarkus.datasource.password="$POSTGRES_PASSWORD" \
  ghcr.io/projectnessie/nessie-server-admin:0.94.0 \
  export --path "$EXPORT_FILE" --commit-batch-size 1000

(cd "$OUT_DIR" && sha256sum * > SHA256SUMS.txt)
find "$BASE_DIR" -mindepth 1 -maxdepth 1 -type d -mtime +"$RETENTION_DAYS" -print -exec rm -rf {} +

echo "[nessie-backup] done: $OUT_DIR"
