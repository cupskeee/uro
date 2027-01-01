-- D-162: whether play itself may end a plot the world's author wrote. Off for every one there is,
-- as before (D-52). Snapshots taken before this don't carry it and are skipped (snapshot v5).
ALTER TABLE proj_threads ADD COLUMN ends_in_play BOOLEAN NOT NULL DEFAULT FALSE;
