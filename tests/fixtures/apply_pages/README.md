# Pages that stopped real applications (2026-09-30)

Each file is a real page cut down to the markup that mattered: the same tags,
roles, classes, labels and loading behaviour, without the site's scripts and
styles. `{{BASE}}` is the origin the page was served from; `{{CAREERS}}` is the
same test server under another origin (the employer's own site, as seen from
LinkedIn); `{{ATS}}` is it under a host name an ATS frame would have. tests/test_apply_discovery.py serves them.

| file | cut down from | what went wrong |
|---|---|---|
| linkedin_job.html | linkedin.com/jobs/view/… (signed in) | footer "Select language" picker read as a one-field form, so Apply was a "submit" and never pressed. Its blue Apply is a link that opens a new tab through LinkedIn's `/safety/go/?url=…` redirect |
| newtab_button_job.html | the same Apply as a script button (`window.open`) | Chrome's pop-up blocker refuses the new tab when the click is not a person's: the press did nothing |
| phenom_job.html | careers.climatektechnologies.com/…/job/JR-40017/… | the job widget (and its Apply Now) is drawn lazily: never, in a hidden tab |
| phenom_search.html | careers.climatektechnologies.com/global/en/search-results | filters ("Sales (530) Jobs", "Sort by") texted as questions; the pager's Next pressed as a form step |
| ticketnest_job.html | ticketnest.com/jobs/8100042?gh_jid=8100042 | Greenhouse frame added when scrolled into view: never, in a hidden tab; footer "text me the app" box read as the form |
| greenhouse_embed.html | job-boards.greenhouse.io/embed/job_app | the form in that frame |
| clipcast_job.html | careers.clipcastus.com/us/position/…/detail | app draws on an animation frame: blank in a hidden tab; Apply is a `<span>` |
| form.html | — | where the test Apply buttons lead |
| submit_*.html | (made up; QA's and the reviewer's cases) | NEVER-SUBMIT: small real applications whose submit is labelled "Apply". Their boxes must count as fields and the Apply must never be pressed |
| aside_*.html | (made up; round 2 of the ship gate's QA cases) | NEVER-SUBMIT: boxes the furniture rules set aside (cookie/nav/search/chatbot/facet wrappers, a footer, "Sort by") next to a button that would send them. No rule may press it, and the page refuses a direct press. `aside_link.html`: a plain link there is still followed, by loading its address |
