-- unknown 不重试、不换模型。确认根因后在 registry.RULES 登记完整类型与边界，复用 policy 动作。
-- 旧记录没有 exception 时暂用 exc_module 与 exc_type；新记录保留完整限定名、异常链与堆栈。

select
  coalesce(error_json->>'exception', concat_ws('.', error_json->>'exc_module', error_json->>'exc_type')) as exception,
  error_json->>'boundary' as boundary,
  error_json->>'operation' as operation,
  count(*) as n,
  max(created_at) as latest
from model_calls
where error_json->>'code' = 'UNKNOWN'
  and created_at > now() - interval '7 days'
group by 1, 2, 3
order by n desc, latest desc;
