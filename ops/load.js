import http from 'k6/http';
import { check } from 'k6';

export const options = {
  scenarios: { burst: {
    executor: 'constant-arrival-rate', rate: 2, timeUnit: '1s',
    duration: __ENV.DURATION || '45s', preAllocatedVUs: 5,
  }},
  thresholds: { checks: ['rate==1'], dropped_iterations: ['count==0'] },
};

export default function () {
  const id = 'xxxxxxxx-xxxx-4xxx-8xxx-xxxxxxxxxxxx'.replace(/x/g,
    () => Math.floor(Math.random()*16).toString(16));
  const res = http.post((__ENV.API || 'http://localhost:8000')+'/jobs',
    JSON.stringify({id, query:'offline load'}), {headers:{'Content-Type':'application/json'}});
  check(res, {'accepted': r => r.status === 200 && r.json('id') === id});
}
