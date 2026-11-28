-- Hash of a board's internships as last written (see pipeline.interns_hash). A big board whose
-- other postings churn but whose internships are unchanged skips rewriting every one of them.
alter table companies add column if not exists jobs_hash text;
