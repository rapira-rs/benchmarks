"""Unit tests for box/provision-db.sh PostgreSQL setup idempotency."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "box/provision-db.sh"

FAKE_COMMANDS = r'''
sudo() {
  printf '%s\n' "$*" >> "$HOME/sudo.log"
  if [ "$1" = "-u" ]; then
    shift 2
  fi
  "$@"
}
postgresql-setup() {
  printf 'initdb\n' >> "$HOME/initdb.log"
  if [ -f "$PGDATA/PG_VERSION" ]; then
    echo "Data directory $PGDATA is not empty!" >&2
    return 1
  fi
  mkdir -p "$PGDATA"
  printf '18\n' > "$PGDATA/PG_VERSION"
  printf '# default config\n' > "$PGDATA/postgresql.conf"
}
chown() { return 0; }
systemctl() { printf '%s\n' "$*" >> "$HOME/systemctl.log"; }
pg_isready() { return 0; }
'''

CONFIGURE_CASES = [
    {"name": "fresh PGDATA runs initdb once and includes bench config", "runs": 1, "initdb_calls": 1},
    {"name": "rerun on initialized PGDATA skips initdb and keeps single include line", "runs": 2, "initdb_calls": 1},
]


class ProvisionDbTest(unittest.TestCase):
    def test_configure_postgres_idempotency(self):
        for case in CONFIGURE_CASES:
            with self.subTest(name=case["name"]), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                pgdata = home / "pgdata"
                pgdata.mkdir()
                body = f'. "{SCRIPT}"\nPGDATA={pgdata}\n' + FAKE_COMMANDS
                body += "configure_postgres\n" * case["runs"]
                env = dict(os.environ, HOME=tmp, BENCH=str(home / "bench"), RIG=str(ROOT))
                proc = subprocess.run(["bash", "-c", body], env=env, text=True, capture_output=True, check=False)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                init_calls = (home / "initdb.log").read_text().splitlines()
                self.assertEqual(len(init_calls), case["initdb_calls"])
                sudo_calls = (home / "sudo.log").read_text().splitlines()
                self.assertIn(f"test -f {pgdata}/PG_VERSION", sudo_calls)
                pg_conf_lines = (pgdata / "postgresql.conf").read_text().splitlines()
                self.assertEqual(pg_conf_lines.count("include = 'rapira-bench.conf'"), 1)
                self.assertTrue((pgdata / "rapira-bench.conf").is_file())
                self.assertIn("host    bench           bench           10.0.0.0/8", (pgdata / "pg_hba.conf").read_text())


if __name__ == "__main__":
    unittest.main()
