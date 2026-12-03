#!/usr/bin/env bash
# Provisions the dedicated PostgreSQL box for the read-only database benchmark targets.
#
# Results:
#   PostgreSQL listening on :5432 with read-only user "bench" and database "bench"
#   /opt/bench/db.json   the PostgreSQL server version line
set -euo pipefail
# shellcheck source=box/lib.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

PGDATA=/var/lib/pgsql/data
DB_USER=bench
DB_NAME=bench
DB_PASS=rapirabench

system_knobs() {
  sudo tee /etc/sysctl.d/90-rapira-bench.conf >/dev/null <<'CONF'
net.core.somaxconn = 65535
CONF
  sudo sysctl -q -p /etc/sysctl.d/90-rapira-bench.conf
  sudo tee /etc/security/limits.d/90-rapira-bench.conf >/dev/null <<'CONF'
fedora soft nofile 1048576
fedora hard nofile 1048576
postgres soft nofile 1048576
postgres hard nofile 1048576
CONF
}

configure_postgres() {
  if ! sudo test -f "$PGDATA/PG_VERSION"; then
    sudo postgresql-setup --initdb
  fi
  sudo tee "$PGDATA/rapira-bench.conf" >/dev/null <<'CONF'
listen_addresses = '*'
max_connections = 512
shared_buffers = '1GB'
effective_cache_size = '4GB'
work_mem = '8MB'
password_encryption = 'scram-sha-256'
synchronous_commit = off
autovacuum = off
checkpoint_timeout = '1h'
logging_collector = off
log_min_messages = warning
CONF
  sudo chown postgres:postgres "$PGDATA/rapira-bench.conf"
  sudo chmod 0600 "$PGDATA/rapira-bench.conf"
  if ! sudo grep -qxF "include = 'rapira-bench.conf'" "$PGDATA/postgresql.conf"; then
    echo "include = 'rapira-bench.conf'" | sudo tee -a "$PGDATA/postgresql.conf" >/dev/null
  fi
  sudo tee "$PGDATA/pg_hba.conf" >/dev/null <<'CONF'
local   all             postgres                                peer
local   all             all                                     scram-sha-256
host    all             all             127.0.0.1/32            scram-sha-256
host    all             all             ::1/128                 scram-sha-256
host    bench           bench           10.0.0.0/8              scram-sha-256
host    bench           bench           172.16.0.0/12           scram-sha-256
host    bench           bench           192.168.0.0/16          scram-sha-256
CONF
  sudo chown postgres:postgres "$PGDATA/pg_hba.conf"
  sudo chmod 0600 "$PGDATA/pg_hba.conf"
  sudo systemctl enable postgresql
  sudo systemctl restart postgresql
  for _ in $(seq 1 30); do
    pg_isready -q && break
    sleep 0.5
  done
  pg_isready -q || die "postgresql did not start"
}

seed_database() {
  local schema=$RIG/apps/db/schema.sql worlds fortunes
  [ -f "$schema" ] || die "$schema is missing"
  (cd / && sudo -u postgres psql -v ON_ERROR_STOP=1) <<SQL
DO \$\$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '$DB_USER') THEN
    CREATE ROLE $DB_USER LOGIN PASSWORD '$DB_PASS';
  ELSE
    ALTER ROLE $DB_USER WITH LOGIN PASSWORD '$DB_PASS';
  END IF;
END
\$\$;
SQL
  if ! (cd / && sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname = '$DB_NAME'") | grep -q '^1$'; then
    (cd / && sudo -u postgres createdb "$DB_NAME")
  fi
  (cd / && sudo -u postgres psql -v ON_ERROR_STOP=1 -d "$DB_NAME") <"$schema"
  (cd / && sudo -u postgres psql -v ON_ERROR_STOP=1 -d "$DB_NAME" -c "VACUUM FREEZE ANALYZE world;" -c "VACUUM FREEZE ANALYZE fortune;")
  worlds=$(PGPASSWORD=$DB_PASS psql -h 127.0.0.1 -U "$DB_USER" -d "$DB_NAME" -tAc "SELECT count(*) FROM world")
  fortunes=$(PGPASSWORD=$DB_PASS psql -h 127.0.0.1 -U "$DB_USER" -d "$DB_NAME" -tAc "SELECT count(*) FROM fortune")
  [ "$worlds" = 10000 ] || die "world has $worlds rows, expected 10000"
  [ "$fortunes" = 12 ] || die "fortune has $fortunes rows, expected 12"
}

main() {
  echo "==> packages"
  sudo dnf -y install postgresql-server postgresql ethtool curl tar python3 chrony
  echo "==> system knobs"
  system_knobs
  echo "==> clock"
  check_clock
  sudo install -d -o fedora -g fedora "$BENCH"
  echo "==> postgresql"
  configure_postgres
  echo "==> seed database"
  seed_database
  rm -f "$BENCH/db.json"
  local pg_ver
  pg_ver=$(PGPASSWORD=$DB_PASS psql -h 127.0.0.1 -U "$DB_USER" -d "$DB_NAME" -tAc "SHOW server_version")
  python3 "$HELPER" record-version "$BENCH/db.json" postgres "PostgreSQL $pg_ver"
  echo "==> db provisioned: $(tr -d '\n' <"$BENCH/db.json")"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  main "$@"
fi
