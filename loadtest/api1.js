// Đo hiệu năng API 1 (KPI theo tỉnh/ngày) — tiêu chí "p50/p95 API 1 ở 50 request đồng thời".
//
//   docker compose run --rm k6 run /scripts/api1.js                          # qua gateway
//   docker compose run --rm -e VIA=direct k6 run /scripts/api1.js            # gọi thẳng FastAPI, bỏ gateway
//   docker compose run --rm -e VARY=1 k6 run /scripts/api1.js                # 60 tổ hợp tháng × tỉnh (cache ấm nhanh)
//   docker compose run --rm -e VARY=2 k6 run /scripts/api1.js                # khoảng ngày ngẫu nhiên (~50k tổ hợp, gần như không trúng cache)
//   docker compose run --rm -e VIA=dab -e VARY=2 k6 run /scripts/api1.js     # cùng truy vấn trên DAB (profile dab), không cache
//
// VIA: gateway | direct | dab
import http from 'k6/http';
import { check } from 'k6';

const VIA = __ENV.VIA || 'gateway';
const BASE = { direct: __ENV.DIRECT_URL, dab: __ENV.DAB_URL }[VIA] || __ENV.GATEWAY_URL;
const VARY = __ENV.VARY || '0';

const PROVINCES = ['Ha Noi', 'Ho Chi Minh', 'Da Nang', 'Hai Phong', 'Can Tho'];

function pad(n) { return String(n).padStart(2, '0'); }

function iso(d) { return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`; }

function path(from, to, province) {
  if (VIA === 'dab') {
    // DAB: OData $filter. Ngày phải viết dạng datetime: literal 2025-01-01 thành Edm.Date, MySqlConnector không nhận.
    const f = `call_date ge ${from}T00:00:00Z and call_date le ${to}T00:00:00Z and province eq '${province}'`;
    return `/api/kpi?$filter=${encodeURIComponent(f)}&$first=100`;
  }
  return `/v1/kpi/daily-by-province?from_date=${from}&to_date=${to}&province=${encodeURIComponent(province)}`;
}

function pick(arr) { return arr[Math.floor(Math.random() * arr.length)]; }

function params() {
  if (VARY === '2') {
    const start = new Date(Date.UTC(2025, 0, 1 + Math.floor(Math.random() * 338)));
    const end = new Date(start.getTime() + Math.floor(Math.random() * 28) * 86400000);
    return [iso(start), iso(end), pick(PROVINCES)];
  }
  const month = VARY === '1' ? 1 + Math.floor(Math.random() * 12) : 3;
  const province = VARY === '1' ? pick(PROVINCES) : 'Ha Noi';
  return [`2025-${pad(month)}-01`, `2025-${pad(month)}-28`, province];
}

export const options = {
  scenarios: {
    api1: { executor: 'constant-vus', vus: Number(__ENV.VUS || 50), duration: __ENV.DURATION || '60s' },
  },
  thresholds: { http_req_failed: ['rate<0.01'] },
  summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'p(99)', 'max'],
};

export default function () {
  const res = http.get(BASE + path(...params()), {
    headers: { apikey: __ENV.API_KEY, 'Accept-Encoding': 'gzip' },
    timeout: '65s', // client 65s > gateway 62s > API 60s > StarRocks 55s
    tags: { via: VIA },
  });
  check(res, { 'status 200': (r) => r.status === 200 });
}
