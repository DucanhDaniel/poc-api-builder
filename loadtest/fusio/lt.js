// k6: MODE=vus (VUS người dùng liên tục, DUR) hoặc MODE=rate (RPS cố định, DUR). TOKEN, URL qua env.
import http from 'k6/http';
import { Counter } from 'k6/metrics';

const ok = new Counter('code_200');
const limited = new Counter('code_429');
const other = new Counter('code_other');
const MODE = __ENV.MODE || 'vus';
const DUR = __ENV.DUR || '30s';

export const options = {
  scenarios: MODE === 'rate'
    ? { s: { executor: 'constant-arrival-rate', rate: Number(__ENV.RPS || 100), timeUnit: '1s', duration: DUR,
             preAllocatedVUs: Number(__ENV.VUS || 100), maxVUs: Number(__ENV.VUS || 100) } }
    : { s: { executor: 'constant-vus', vus: Number(__ENV.VUS || 50), duration: DUR } },
  summaryTrendStats: ['p(50)', 'p(95)', 'p(99)', 'max'],
};

const params = { headers: { Authorization: 'Bearer ' + __ENV.TOKEN }, responseCallback: http.expectedStatuses(200, 429) };

export default function () {
  const r = http.get(__ENV.URL || ('http://fusio/lt/static' + (__ENV.SUFFIX || '')), params);
  if (r.status === 200) ok.add(1); else if (r.status === 429) limited.add(1); else other.add(1);
}
