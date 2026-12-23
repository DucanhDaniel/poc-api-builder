// Data API Platform: API nặng có làm API nhẹ chậm không?
//
// Hai luồng chạy cùng lúc, cùng một người dùng gọi (tốc độ được duyệt để rất cao để không lẫn vào phép đo):
//   heavy: caller_usage, khoảng ngày 180-366 ngày ngẫu nhiên (GROUP BY trên bảng chi tiết, gần như không trúng cache)
//   light: kpi_daily_by_province, khoảng ngày ≤ 31 ngày ngẫu nhiên (đọc bảng tổng hợp)
//
//   docker compose run --rm -e DAPI_TOKEN=<access token của client dapi-*> k6 run /scripts/dapi_resources.js
//   -e HEAVY_VUS=0          chỉ chạy luồng nhẹ (mốc so sánh)
//   -e LIGHT_VUS=10 -e HEAVY_VUS=40 -e DURATION=40s
//
// Gọi thẳng dapi-api trong mạng poc-net (bỏ netserve): quyền gọi của người dùng phải có IP chứa dải mạng poc-net.
// Token sống vài phút (CLIENT_TOKEN_LIFESPAN_SEC): đủ cho một lần chạy ngắn.
import http from 'k6/http';
import { sleep } from 'k6';
import { Counter, Trend } from 'k6/metrics';

const DAPI = __ENV.DAPI_URL || 'http://dapi-api:8080';
const LIGHT_VUS = Number(__ENV.LIGHT_VUS || 10);
const HEAVY_VUS = Number(__ENV.HEAVY_VUS || 40);
const DURATION = __ENV.DURATION || '40s';

const CODES = ['OK', 'API_BUSY', 'DB_BUSY', 'BUSY', 'QUERY_RESOURCE_LIMIT', 'QUERY_TIMEOUT', 'CONCURRENCY_LIMITED', 'OTHER'];
const lightMs = new Trend('light_ms', true);
const heavyMs = new Trend('heavy_ms', true);
const lightCodes = Object.fromEntries(CODES.map(c => [c, new Counter(`light_${c}`)]));
const heavyCodes = Object.fromEntries(CODES.map(c => [c, new Counter(`heavy_${c}`)]));

const scenarios = {
  light: { executor: 'constant-vus', vus: LIGHT_VUS, duration: DURATION, exec: 'light' },
};
if (HEAVY_VUS > 0) scenarios.heavy = { executor: 'constant-vus', vus: HEAVY_VUS, duration: DURATION, exec: 'heavy' };

export const options = { scenarios, summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'p(99)', 'max'] };

export function setup() {
  if (!__ENV.DAPI_TOKEN) throw new Error('Thiếu DAPI_TOKEN (access token lấy từ /oauth/token bằng client dapi-* của người dùng)');
  return { token: __ENV.DAPI_TOKEN };
}

const pad = n => String(n).padStart(2, '0');
const iso = d => `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
const day = n => new Date(Date.UTC(2025, 0, 1 + n));
const PROVINCES = ['Ha Noi', 'Ho Chi Minh', 'Da Nang', 'Hai Phong', 'Can Tho'];

function call(path, token, trend, codes) {
  const res = http.get(DAPI + path, { headers: { Authorization: `Bearer ${token}` }, timeout: '65s' });
  let code = 'OK';
  if (res.status !== 200) {
    try { code = res.json('error.code'); } catch (e) { code = 'OTHER'; }
    if (!codes[code]) code = 'OTHER';
  }
  codes[code].add(1);
  if (res.status === 200) trend.add(res.timings.duration);
  // Bên gọi tử tế: 429/503 thì chờ đúng Retry-After rồi mới gọi lại (không dội lại ngay)
  if ((res.status === 429 || res.status === 503) && res.headers['Retry-After']) sleep(Number(res.headers['Retry-After']));
}

export function light(data) {
  const s = Math.floor(Math.random() * 334);
  const e = s + Math.floor(Math.random() * 31);
  const p = PROVINCES[Math.floor(Math.random() * PROVINCES.length)];
  call(`/v1/kpi/daily-by-province?from_date=${iso(day(s))}&to_date=${iso(day(e))}&province=${encodeURIComponent(p)}`,
    data.token, lightMs, lightCodes);
}

export function heavy(data) {
  const s = Math.floor(Math.random() * 180);
  const e = Math.min(364, s + 180 + Math.floor(Math.random() * 186));
  const minCalls = 1 + Math.floor(Math.random() * 30);
  call(`/v1/cdr/caller-usage?from_date=${iso(day(s))}&to_date=${iso(day(e))}&min_calls=${minCalls}&limit=100`,
    data.token, heavyMs, heavyCodes);
}
