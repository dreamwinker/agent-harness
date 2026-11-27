-- 0001_init.sql — M1 的数据契约（对应 AGENTS.md §6）。
-- 规则：迁移只增不改。要改结构就新开 0002_xxx.sql，别动这个文件。

create table tasks (
  id            uuid primary key,
  goal          text not null,
  status        text not null,            -- created|running|waiting_approval|succeeded|failed|aborted
  budget_tokens int,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now()
);

-- 状态列的取值由应用层（fsm.py）保证；这里加约束是为了让"绕过 fsm 直接写库"
-- 这种错误在第一次发生时就炸掉，而不是等到 inspect 时才发现出现了未知状态。
alter table tasks add constraint tasks_status_check check (
  status in ('created','running','waiting_approval','succeeded','failed','aborted')
);

create table events (
  task_id     uuid not null references tasks(id),
  seq         bigint not null,          -- 每个 task 内从 1 递增，严格连续
  kind        text not null,            -- phase_enter|llm_request|llm_response|tool_call|tool_result
                                        -- |approval_request|approval_decision|error|note
  payload     jsonb not null,
  idem_key    text,                     -- llm: sha256(model|params|messages)  tool: sha256(tool|args|image)
  created_at  timestamptz not null default now(),
  primary key (task_id, seq)
);

alter table events add constraint events_kind_check check (
  kind in ('phase_enter','llm_request','llm_response','tool_call','tool_result',
           'approval_request','approval_decision','error','note')
);

-- inspect 的时间线按 (task_id, seq) 扫，PK 已经覆盖；按 kind 过滤的聚合查询用这条。
create index events_task_kind_idx on events (task_id, kind);

create table snapshots (
  task_id     uuid not null references tasks(id),
  seq         bigint not null,          -- 快照对应的最后一条事件
  state       jsonb not null,           -- 完整 FSM 状态（messages 引用 artifact hash，不内联）
  created_at  timestamptz not null default now(),
  primary key (task_id, seq)
);

create table artifacts (
  hash        text primary key,         -- sha256 hex，内容寻址
  kind        text not null,            -- llm_request|llm_response|tool_result|file
  payload     jsonb not null,
  created_at  timestamptz not null default now()
);

create table effects (                 -- 副作用幂等表
  task_id     uuid not null references tasks(id),
  idem_key    text not null,
  intent_at   timestamptz not null default now(),
  applied_at  timestamptz,
  result      jsonb,
  primary key (task_id, idem_key)
);

create table approvals (
  id          uuid primary key,
  task_id     uuid not null references tasks(id),
  seq         bigint not null,
  tool        text not null,
  args        jsonb not null,
  risk        text not null,            -- low|medium|high
  status      text not null,            -- pending|approved|rejected|timeout
  decided_by  text,
  decided_at  timestamptz,
  expires_at  timestamptz
);

alter table approvals add constraint approvals_status_check check (
  status in ('pending','approved','rejected','timeout')
);

create index approvals_pending_idx on approvals (task_id, status);
