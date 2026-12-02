-- Deterministic mixed-route wrk2 workload for apps/web/.
-- Reuses the RESULT JSON done() reporter from loader/wrk2-report.lua.
-- Every request is pre-formatted once in init() so request() does zero allocations.

local script_dir = debug.getinfo(1, "S").source:match("^@(.*/)") or "./"
dofile(script_dir .. "../../loader/wrk2-report.lua")

local function read_all(path)
  local fh, err = io.open(path, "rb")
  if not fh then
    error("cannot open " .. path .. ": " .. tostring(err))
  end
  local data = fh:read("*a")
  fh:close()
  return data
end

local reqs = {}
local idx = 0

function init(args)
  local echo_body = read_all(script_dir .. "echo.json")
  local upload_body = read_all(script_dir .. "upload.multipart")

  local r_item_1 = wrk.format("GET", "/api/item?id=1", {}, nil)
  local r_item_2 = wrk.format("GET", "/api/item?id=2", {}, nil)
  local r_item_3 = wrk.format("GET", "/api/item?id=3", {}, nil)
  local r_item_4 = wrk.format("GET", "/api/item?id=4", {}, nil)
  local r_item_5 = wrk.format("GET", "/api/item?id=5", {}, nil)
  local r_item_6 = wrk.format("GET", "/api/item?id=6", {}, nil)
  local r_echo = wrk.format("POST", "/api/echo", { ["Content-Type"] = "application/json" }, echo_body)
  local r_upload = wrk.format(
    "POST",
    "/api/upload",
    { ["Content-Type"] = "multipart/form-data; boundary=----RapiraBenchBoundary" },
    upload_body
  )
  local r_fortunes = wrk.format("GET", "/fortunes", { ["Accept-Encoding"] = "gzip" }, nil)
  local r_feed = wrk.format("GET", "/api/feed", { ["Accept-Encoding"] = "zstd" }, nil)
  local r_css_plain = wrk.format("GET", "/assets/app.css", {}, nil)
  local r_css_gzip = wrk.format("GET", "/assets/app.css", { ["Accept-Encoding"] = "gzip" }, nil)

  -- 20 interleaved slots: 30% JSON GET, 20% JSON POST, 10% multipart upload,
  -- 15% fortunes HTML (gzip), 5% 64 KiB feed (zstd), 20% static hit (half plain, half gzip).
  reqs = {
    r_item_1,
    r_css_plain,
    r_echo,
    r_fortunes,
    r_item_2,
    r_upload,
    r_css_gzip,
    r_item_3,
    r_echo,
    r_feed,
    r_item_4,
    r_css_plain,
    r_fortunes,
    r_echo,
    r_item_5,
    r_upload,
    r_css_gzip,
    r_item_6,
    r_echo,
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
