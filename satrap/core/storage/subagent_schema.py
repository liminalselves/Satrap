"""子会话目录的共享数据库结构, 供运行时和会话归档使用"""

SUBAGENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS coding_subagents (
    scope TEXT NOT NULL, id TEXT NOT NULL, dispatch TEXT NOT NULL, position INTEGER NOT NULL,
    owner TEXT NOT NULL, worktree_id TEXT, workspace TEXT NOT NULL, task TEXT NOT NULL, options TEXT NOT NULL,
    initial_run_id TEXT NOT NULL, run_id TEXT NOT NULL, input TEXT NOT NULL,
    deadline REAL, boot TEXT NOT NULL, state TEXT NOT NULL, updated_at REAL NOT NULL,
    PRIMARY KEY(scope,id), UNIQUE(scope,dispatch,position)
);
CREATE INDEX IF NOT EXISTS coding_subagents_recent ON coding_subagents(scope,owner,updated_at,id);
"""
"""父会话持有子会话目录, 子会话历史及步骤使用同库的通用执行表"""
