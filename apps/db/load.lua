-- Deterministic read-only PostgreSQL wrk2 workload for apps/db/.
-- Reuses the RESULT JSON done() reporter from loader/wrk2-report.lua.
-- Every request is pre-formatted once in init() so request() does zero allocations.

local script_dir = debug.getinfo(1, "S").source:match("^@(.*/)") or "./"
dofile(script_dir .. "../../loader/wrk2-report.lua")

local reqs = {}
local idx = 0

function init(args)
  local r_db_1 = wrk.format("GET", "/db?id=1", {}, nil)
  local r_db_2 = wrk.format("GET", "/db?id=1234", {}, nil)
  local r_db_3 = wrk.format("GET", "/db?id=2468", {}, nil)
  local r_db_4 = wrk.format("GET", "/db?id=3701", {}, nil)
  local r_db_5 = wrk.format("GET", "/db?id=4935", {}, nil)
  local r_db_6 = wrk.format("GET", "/db?id=6172", {}, nil)
  local r_db_7 = wrk.format("GET", "/db?id=7409", {}, nil)
  local r_db_8 = wrk.format("GET", "/db?id=8642", {}, nil)
  local r_q_1 = wrk.format("GET", "/queries?queries=5&seed=1", {}, nil)
  local r_q_2 = wrk.format("GET", "/queries?queries=5&seed=2", {}, nil)
  local r_q_3 = wrk.format("GET", "/queries?queries=5&seed=3", {}, nil)
  local r_q_4 = wrk.format("GET", "/queries?queries=5&seed=4", {}, nil)
  local r_q_5 = wrk.format("GET", "/queries?queries=5&seed=5", {}, nil)
  local r_q_6 = wrk.format("GET", "/queries?queries=5&seed=6", {}, nil)
  local r_fortunes = wrk.format("GET", "/fortunes", {}, nil)

  -- 20 interleaved slots: 40% single-row lookup (/db), 30% five-query batch (/queries?queries=5),
  -- 30% full-table sort and HTML render (/fortunes).
  reqs = {
    r_db_1,
    r_q_1,
    r_fortunes,
    r_db_2,
    r_q_2,
    r_fortunes,
    r_db_3,
    r_db_4,
    r_q_3,
    r_fortunes,
    r_db_5,
    r_q_4,
    r_fortunes,
    r_db_6,
    r_q_5,
    r_fortunes,
    r_db_7,
    r_db_8,
    r_q_6,
    r_fortunes,
  }
end

function request()
  idx = idx + 1
  if idx > #reqs then
    idx = 1
  end
  return reqs[idx]
end
