-- Finding a world's commits and campaigns read every row of the whole database: listing N worlds
-- (`GET /worlds`) read all commits N times, 25 s a call at 31,000 worlds. A world's own rows are
-- now found by index, as a branch's already were.
CREATE INDEX IF NOT EXISTS commits_world_idx ON commits (world_id);
CREATE INDEX IF NOT EXISTS campaigns_world_idx ON campaigns (world_id);
CREATE INDEX IF NOT EXISTS campaigns_branch_idx ON campaigns (branch_id);
