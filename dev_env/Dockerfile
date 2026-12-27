# syntax=docker/dockerfile:1
FROM postgres:16 AS pg
FROM milvusdb/milvus:v2.6.27
USER root
RUN set -eux; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update; \
    apt-get install -y --no-install-recommends curl ca-certificates gosu; \
    curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /usr/share/keyrings/pgdg.asc; \
    . /etc/os-release; \
    echo "deb [signed-by=/usr/share/keyrings/pgdg.asc] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" > /etc/apt/sources.list.d/pgdg.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends postgresql-common; \
    echo 'create_main_cluster = false' > /etc/postgresql-common/createcluster.conf; \
    apt-get install -y --no-install-recommends postgresql-16; \
    rm -rf /var/lib/apt/lists/*; \
    mkdir -p /docker-entrypoint-initdb.d
COPY --from=pg /usr/local/bin/docker-entrypoint.sh /usr/local/bin/start-postgres
ENV PATH="/usr/lib/postgresql/16/bin:${PATH}" PG_MAJOR=16 PGDATA=/var/lib/postgresql/data \
    LANG=C.UTF-8 ETCD_USE_EMBED=true ETCD_DATA_DIR=/var/lib/milvus/etcd \
    ETCD_CONFIG_PATH=/milvus/configs/embedEtcd.yaml COMMON_STORAGETYPE=local DEPLOY_MODE=STANDALONE
COPY embedEtcd.yaml /milvus/configs/embedEtcd.yaml
COPY <<'START' /usr/local/bin/start-db
#!/bin/bash
set -Eeuo pipefail
shutdown() {
    trap - TERM INT EXIT
    kill -TERM "$mv" 2>/dev/null || true
    kill -INT "$pg" 2>/dev/null || true
    wait || true
}
start-postgres postgres -c "listen_addresses=*" &
pg=$!
unset POSTGRES_PASSWORD
milvus run standalone &
mv=$!
trap shutdown EXIT
trap 'exit 0' TERM INT
wait -n "$pg" "$mv" || true
echo 'A database process exited. Stopping the container.' >&2
exit 1
START
RUN sed -i 's/\r$//' /usr/local/bin/start-db && chmod +x /usr/local/bin/start-db /usr/local/bin/start-postgres && bash -n /usr/local/bin/start-db
EXPOSE 5432 19530 9091
ENTRYPOINT ["/usr/local/bin/start-db"]
CMD []
