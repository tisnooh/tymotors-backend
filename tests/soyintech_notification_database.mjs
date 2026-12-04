// Disposable ledger only: no hosted database, email provider or customer data.
import { PGlite } from '../.admin-test-runtime/node_modules/@electric-sql/pglite/dist/index.js';
import { readFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
const db = new PGlite();
await db.exec(`create table public.email_logs(
 id integer primary key, email_type text not null,
 status text not null check(status in ('queued','sent','failed')),
 idempotency_key text unique not null, metadata jsonb default '{}',
 updated_at timestamptz not null default now(),
 constraint email_logs_email_type_check check(email_type in ('payment_confirmed','withdrawal_received')));
 insert into email_logs(id,email_type,status,idempotency_key) values(1,'payment_confirmed','sent','old:customer');`);
const before = (await db.query('select * from email_logs')).rows;
await db.exec(await readFile(new URL('../supabase/migrations/20261204190000_soyintech_paid_notifications.sql',import.meta.url),'utf8'));
assert.deepEqual((await db.query('select * from email_logs')).rows,before);
await db.exec("insert into email_logs(id,email_type,status,idempotency_key) values(2,'supplier_paid_notification','failed','soyintech:paid:order-fixture')");
await assert.rejects(db.exec("insert into email_logs(id,email_type,status,idempotency_key) values(3,'supplier_paid_notification','queued','soyintech:paid:order-fixture')"),/unique constraint/);
await assert.rejects(db.exec("insert into email_logs(id,email_type,status,idempotency_key) values(4,'unknown-type','queued','invalid')"),/check constraint/);
const version = (await db.query('select updated_at from email_logs where id=2')).rows[0].updated_at;
const claim = "update email_logs set status='queued',metadata='{\"retryable\":false}' where id=2 and status='failed' and updated_at=$1 returning id";
assert.equal((await db.query(claim,[version])).rows.length,1);
assert.equal((await db.query(claim,[version])).rows.length,0);
await db.exec("update email_logs set status='sent' where id=2");
assert.equal((await db.query(claim,[version])).rows.length,0);
await db.close();
console.log('Supplier notification SQL: dedicated type accepted, old logs preserved, unknown types rejected, unique per-order key and one failed-only retry claim verified.');
