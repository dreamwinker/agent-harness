-- 0002_tasks_spec.sql — 恢复需要"当初的输入"，而不只是目标。
--
-- 0001 的 tasks 只存了 goal 与预算：工具白名单、步数上限、模型名都不在库里。
-- 进程被杀之后，光凭 goal 无法重建一次等价的执行——工具列表不一样，
-- 同一个 llm_request 算出的 idem_key 就会不同，replay 必然分叉。
-- 所以把"任务输入的完整快照"作为一行 jsonb 存下来，只在创建时写一次。

alter table tasks add column spec jsonb not null default '{}'::jsonb;
