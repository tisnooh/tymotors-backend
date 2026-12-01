-- Manual rollback only. Never alters historical orders or supplier costs.
begin;
alter table public.products drop constraint if exists products_premium_standard_price;
update public.products p set price_cents=v.old_price
from (values ('carplay-screen-10',34900,35000),('carplay-screen-12',48900,49000),
  ('dashcam-4k-pro',27900,28000),('reverse-cam-hd',11900,12000)) v(slug,new_price,old_price)
where p.slug=v.slug and p.price_cents=v.new_price and p.status='draft' and p.stock=0 and not p.is_verified;
commit;
