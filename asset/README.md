# asset/

Person 1's job-applier (AJAP) files. Nothing here is committed: the folder
holds a real resume and profile, so everything but this README is personal
(add them locally; `.gitignore` keeps them out of git).

| File | What | Needed for |
|---|---|---|
| `profile.json` | your applicant profile (start from `config/profile.example.json`) | AJAP's form filling |
| `Resume.pdf` | the resume uploaded to applications (`documents.resume`) | AJAP |
| `resume.tex` | optional LaTeX source (`documents.resume_source`), read for answers and cover letters | AJAP, optional |
| `applied.json` | the ledger of jobs already applied to (written by AJAP) | AJAP |

Other people in AJAP's registry keep theirs in `data/people/<id>/asset/`.
Donna works without any of this: the job applier is optional
(docs/AJAP.md).
