-- 数据模型契约示例。这是数据库“应该是什么样”的完整声明，不是迁移脚本。
-- 迁移文件由工具对比本文件的新旧版本生成，任何 agent 都不手写迁移。
-- 约束（非空、唯一、外键、取值范围）必须写在这里，不要只留在应用代码里。

CREATE TABLE users (
  id          TEXT PRIMARY KEY,
  email       TEXT NOT NULL UNIQUE,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE orders (
  id           TEXT PRIMARY KEY,
  user_id      TEXT NOT NULL REFERENCES users (id),
  status       TEXT NOT NULL CHECK (status IN ('pending', 'paid', 'shipped', 'cancelled')),
  total_cents  INTEGER NOT NULL CHECK (total_cents >= 0),
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 支撑 listOrders 的游标分页
CREATE INDEX orders_user_created_idx ON orders (user_id, created_at DESC, id);
