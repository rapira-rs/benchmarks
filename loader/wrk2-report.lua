-- wrk2 reporter for one stage.
-- The done phase writes one machine-readable line: RESULT {json}.
-- It uses only the wrk Lua API documented in SCRIPTING.
-- Latency values come from the corrected histogram, in microseconds.

-- hdr_mean divides by total_count without a zero guard, so an empty
-- histogram yields NaN. JSON has no NaN, so map it to 0.
local function finite(x)
  if x ~= x or x == math.huge or x == -math.huge then
    return 0
  end
  return x
end

local function int(x)
  return string.format("%.0f", finite(x))
end

done = function(summary, latency, requests)
  local duration_s = summary.duration / 1000000.0
  local rps = 0
  if duration_s > 0 then
    rps = summary.requests / duration_s
  end

  local out = string.format(
    'RESULT {"requests":%s,"bytes":%s,' ..
    '"errors":{"connect":%s,"read":%s,"write":%s,"status":%s,"timeout":%s},' ..
    '"latency_us":{"mean":%.3f,"p50":%s,"p90":%s,"p95":%s,"p99":%s,' ..
    '"p999":%s,"max":%s},"requests_per_sec":%.3f}',
    int(summary.requests), int(summary.bytes),
    int(summary.errors.connect), int(summary.errors.read),
    int(summary.errors.write), int(summary.errors.status),
    int(summary.errors.timeout),
    finite(latency.mean),
    int(latency:percentile(50.0)), int(latency:percentile(90.0)),
    int(latency:percentile(95.0)), int(latency:percentile(99.0)),
    int(latency:percentile(99.9)), int(latency.max),
    finite(rps))

  io.write(out, "\n")
end
