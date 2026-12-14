import { PGlite } from '../.admin-test-runtime/node_modules/@electric-sql/pglite/dist/index.js';
import { readFile } from 'node:fs/promises';
import assert from 'node:assert/strict';

const db = new PGlite();
const owner = 'owner@example.test';
await db.exec(`
  create role anon;
  create role authenticated;
  create role service_role;
  create schema private;
  create table public.orders (
    id uuid primary key default gen_random_uuid(),
    customer_email text,
    sales_channel text default 'website',
    is_test boolean not null default false,
    payment_status text default 'unpaid',
    fulfillment_status text default 'unfulfilled',
    refunded_amount_cents integer default 0
  );
  insert into public.orders (customer_email,payment_status) values ('historical@example.test','paid');
`);
await db.exec(await readFile(new URL('../supabase/migrations/20261211133924_email_event_outbox.sql', import.meta.url), 'utf8'));
const events = async () => (await db.query('select kind, amount_cents from public.order_email_events order by kind, amount_cents')).rows;
assert.deepEqual(await events(), []);
await db.exec(`
  insert into public.orders (customer_email,is_test) values (' Owner@example.test ',true);
  insert into public.orders (customer_email,is_test,sales_channel,payment_status)
    values ('fixture@example.test',true,'diagnostic','paid');
  update public.orders set payment_status='paid' where is_test;
  update public.orders set payment_status='paid' where is_test;
  update public.orders set fulfillment_status='shipped', refunded_amount_cents=500
    where sales_channel='website' and is_test;
  update public.orders set fulfillment_status='shipped', refunded_amount_cents=600
    where sales_channel='website' and is_test;
`);
assert.deepEqual(await events(), [
  {kind: 'order_confirmation', amount_cents: null},
  {kind: 'order_shipped', amount_cents: null},
  {kind: 'payment_confirmed', amount_cents: null},
  {kind: 'refund_confirmed', amount_cents: 500},
  {kind: 'refund_confirmed', amount_cents: 600},
]);
await db.exec("update public.order_email_events set next_attempt_at = now() - interval '1 minute'");
const claim = async (testMode, recipients, limit = 20) =>
  (await db.query('select * from public.claim_order_email_events($1,$2,$3)', [limit,testMode,recipients])).rows;
await db.exec('set role anon');
await assert.rejects(claim(true, [owner]), /permission denied/);
await db.exec('reset role; set role service_role');
assert.equal((await claim(false, [owner])).length, 0);
assert.equal((await claim(true, [])).length, 0);
const [event] = await claim(true, [owner], 1);
assert.ok(event.claim_token);
assert.equal((await claim(true, [owner])).length, 4);
assert.equal((await claim(true, [owner])).length, 0);
await db.exec('reset role');
await db.query("update public.order_email_events set lease_until=now() - interval '1 minute' where id=$1", [event.id]);
await db.exec('set role service_role');
const [reclaimed] = await claim(true, [owner], 1);
assert.equal(reclaimed.id, event.id);
assert.notEqual(reclaimed.claim_token, event.claim_token);
const finish = async token => (await db.query(
  "select public.finish_order_email_event($1,$2,'sent',null) as ok", [event.id, token]
)).rows[0].ok;
assert.equal(await finish(event.claim_token), false);
assert.equal(await finish(reclaimed.claim_token), true);
await db.close();
console.log('Order email events: no backfill, transition deduplication, test isolation, restricted access and lease ownership verified.');
