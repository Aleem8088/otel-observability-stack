// k6 load profile for the orders service.
//
//   docker compose --profile load up k6
//   K6_VUS=25 K6_DURATION=5m docker compose --profile load up k6
//
// Traffic mix: mostly normal orders, some large ones that payments declines
// (amount over limit), and order lookups. Each VU acts as a separate customer.

import http from 'k6/http';
import { check, sleep } from 'k6';

const BASE = __ENV.ORDERS_URL || 'http://localhost:8080';

export const options = {
  scenarios: {
    shoppers: {
      executor: 'ramping-vus',
      startVUs: 1,
      stages: [
        { duration: '30s', target: Number(__ENV.K6_VUS || 10) },
        { duration: __ENV.K6_DURATION || '10m', target: Number(__ENV.K6_VUS || 10) },
        { duration: '15s', target: 0 },
      ],
      gracefulRampDown: '10s',
    },
  },
  // These thresholds describe what the stack should handle with no faults
  // injected. Once you turn faults on, expect them to fail.
  thresholds: {
    'http_req_failed{expected_response:true}': ['rate<0.01'],
    'http_req_duration{name:create_order}': ['p(95)<500'],
  },
};

const SKUS = ['sku-coffee', 'sku-tea', 'sku-mug', 'sku-grinder', 'sku-kettle'];
const params = (name) => ({
  headers: { 'Content-Type': 'application/json' },
  tags: { name },
  // 402 (declined) is a valid business answer, not a failed request.
  responseCallback: http.expectedStatuses(200, 201, 402),
});

export default function () {
  const big = Math.random() < 0.05;
  const order = {
    customer_id: `c-${__VU}`,
    sku: SKUS[Math.floor(Math.random() * SKUS.length)],
    quantity: big ? 50 : 1 + Math.floor(Math.random() * 3),
    unit_price_cents: big ? 2500 : 500 + Math.floor(Math.random() * 4500),
  };

  const res = http.post(`${BASE}/orders`, JSON.stringify(order), params('create_order'));
  check(res, { 'order accepted or declined': (r) => r.status === 201 || r.status === 402 });

  if (res.status === 201 && Math.random() < 0.5) {
    const id = res.json('id');
    const get = http.get(`${BASE}/orders/${id}`, { tags: { name: 'get_order' } });
    check(get, { 'order readable': (r) => r.status === 200 });
  }

  sleep(0.2 + Math.random() * 0.8);
}
