// Disposable PostgreSQL only; no provider credentials or hosted mutations.
import { PGlite } from '../.admin-test-runtime/node_modules/@electric-sql/pglite/dist/index.js';
import { readFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
const db = new PGlite();
const backup = JSON.parse(await readFile(new URL('../docs/pricing/catalog-before-2026-12-01.json', import.meta.url), 'utf8'));
await db.exec(`create table products(id uuid primary key,slug text unique,price_cents integer not null,
  compare_at_price_cents integer,status text,stock integer,is_verified boolean,specs jsonb);
  create table orders(id integer primary key,total_cents integer);
  insert into orders values(1,1999);`);
for (const p of backup.products) {
  await db.query('insert into products values($1,$2,$3,$4,$5,$6,$7,$8)',
    [p.id,p.slug,p.price_cents,p.compare_at_price_cents,p.status,p.stock,p.is_verified,JSON.stringify(p.specs)]);
}
const before = (await db.query('select * from products order by slug')).rows;
const sql = await readFile(new URL('../supabase/migrations/20261201190000_premium_product_pricing.sql', import.meta.url),'utf8');
await db.exec(sql);
const after = (await db.query('select * from products order by slug')).rows;
assert.equal(after.length,42);
assert.equal(after.filter((p,i)=>p.price_cents!==before[i].price_cents).length,4);
assert.equal(after.filter(p=>p.status==='draft' && p.price_cents%1000===900).length,40);
for (let i=0;i<after.length;i++) {
  assert.deepEqual({...after[i],price_cents:before[i].price_cents},before[i]);
}
assert.deepEqual((await db.query('select * from orders')).rows,[{id:1,total_cents:1999}]);
await assert.rejects(db.exec("update products set price_cents=29999 where slug='dashcam-4k-pro'"),/products_premium_standard_price/);
await assert.rejects(db.exec("update products set price_cents=30000 where slug='dashcam-4k-pro'"),/products_premium_standard_price/);
await db.exec("update products set price_cents=29900 where slug='dashcam-4k-pro'");
await assert.rejects(db.exec("update products set status='draft' where slug='staging-checkout-validation'"),/products_premium_standard_price/);
await db.exec("update products set stock=0 where slug='internal-zero-diagnostic'");
await db.close();
console.log('Premium pricing SQL: 42 records audited; 4 prices updated; 40 compliant drafts; technical items and historical orders preserved; invalid future prices rejected.');
