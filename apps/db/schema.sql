-- Deterministic read-only PostgreSQL schema for db-rapira-dispatcher and db-rapira-worker.
-- Seed formulas match apps/db/fixtures.py.

DROP TABLE IF EXISTS world;
DROP TABLE IF EXISTS fortune;

CREATE TABLE world (
  id INTEGER PRIMARY KEY,
  randomnumber INTEGER NOT NULL
);

INSERT INTO world (id, randomnumber)
SELECT g, (((g::bigint * 1103515245 + 12345) % 10000) + 1)::integer
FROM generate_series(1, 10000) AS g;

CREATE TABLE fortune (
  id INTEGER PRIMARY KEY,
  message TEXT NOT NULL
);

INSERT INTO fortune (id, message) VALUES
  (1, 'fortune: No such file or directory'),
  (2, 'A computer scientist is someone who fixes things that aren''t broken.'),
  (3, 'After enough decimal places, nobody gives a damn.'),
  (4, 'A bad random number generator: 1, 1, 1, 1, 1, 4.33e+67, 1, 1, 1'),
  (5, 'A computer program does what you tell it to do, not what you want it to do.'),
  (6, 'Emacs is a nice operating system, but I prefer UNIX. — Tom Christaensen'),
  (7, 'Any program that runs right is obsolete.'),
  (8, 'A list is only as strong as its weakest link. — Donald Knuth'),
  (9, 'Feature: A bug with seniority.'),
  (10, 'Computers make very fast, very accurate mistakes.'),
  (11, '<script>alert("This should not be displayed in a browser alert box.");</script>'),
  (12, 'フレームワークのベンチマーク');

REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO bench;
GRANT SELECT ON TABLE world, fortune TO bench;
