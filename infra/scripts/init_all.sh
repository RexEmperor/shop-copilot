#!/usr/bin/env bash
# 一键幂等初始化 MySQL (agent + shop)、PostgreSQL (pgvector) 与 RAG 向量知识库
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
ENV_FILE="${ENV_FILE:-$ROOT/infra/.env}"
set -a
source "$ENV_FILE"
set +a

COMPOSE=(docker compose --env-file "$ENV_FILE" -f "$ROOT/infra/docker-compose.yml")

echo "==> 1. 初始化 MySQL agent 会话库与 shop 业务库"
"${COMPOSE[@]}" exec -T mysql env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot --default-character-set=utf8mb4 < "$ROOT/infra/schema/agent.sql"

EXISTING_TABLES=$("${COMPOSE[@]}" exec -T mysql env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot --batch --skip-column-names -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='shop' AND table_name='product'")
if [[ "$EXISTING_TABLES" == "0" ]]; then
  "${COMPOSE[@]}" exec -T mysql env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot --default-character-set=utf8mb4 < "$ROOT/infra/schema/shop.sql"
fi

SEED_COUNT=$("${COMPOSE[@]}" exec -T mysql env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot --batch --skip-column-names -e "SELECT COUNT(*) FROM shop.product")
if [[ "$SEED_COUNT" == "0" ]]; then
  "${COMPOSE[@]}" exec -T mysql env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot --default-character-set=utf8mb4 < "$ROOT/infra/schema/shop_seed.sql"
fi

echo "==> 2. 初始化 PostgreSQL pgvector 知识库表"
"${COMPOSE[@]}" exec -T postgres env PGPASSWORD="$PG_PASSWORD" psql -U postgres -d rag < "$ROOT/infra/schema/rag.sql"

echo "==> 3. 校验数据库结构"
"$ROOT/infra/schema/verify_shop.sh"
"$ROOT/infra/schema/verify_rag.sh"

echo "==> 4. 执行 RAG 知识库幂等增量入库（需本机 Ollama bge-m3 与 business-api 已启动）"
if "${COMPOSE[@]}" ps --services --filter "status=running" | grep -q "^agent-runtime$"; then
  "${COMPOSE[@]}" exec -T agent-runtime uv run --no-sync python -m app.rag.ingest
else
  (cd "$ROOT/agent-runtime" && uv run python -m app.rag.ingest)
fi

echo "✅ 初始化全部完成！"
