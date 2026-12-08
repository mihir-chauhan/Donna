# Integrations: what's built in and how to add one

Every integration is optional. Donna's core (iMessage chat, memory, notes,
reminders, background tasks) needs none of them.

## Built in

| Integration | Turn it on | Turn it off | Code |
|---|---|---|---|
| Outlook / Microsoft 365 mail + calendar | person `"calendar": "outlook"` in people.json, then `python -m donna login outlook --person <id>` | `"calendar": "none"` | `donna/_cap_msgraph.py`, `donna/_cap_outlook_web.py` |
| Google Calendar | `"calendar": "google"`, then `python -m donna login google --person <id>` | `"calendar": "none"` | `donna/_cap_google.py` |
| Brightspace (D2L) | `brightspace_url` (+ `sso_users`) in config.json, then `python -m donna login brightspace --person <id>` | leave `brightspace_url` empty | `donna/_cap_brightspace.py`, `_cap_brightspace_mcp.py` (optional brightspace-mcp-server engine) |
| Apple Find My ("near me", "where am I") | on by default when Find My shares the person's location with this Mac's Apple ID; grant Accessibility | `"findmy": false` in config.json (or `DONNA_FINDMY=0`) | `donna/_cap_findmy.py` |
| Weather, places, hours, directions | nothing (NWS / Open-Meteo / Google Maps pages); `GOOGLE_MAPS_API_KEY` optional | n/a | `donna/_cap_local.py` |
| FaceTime Audio calls | `call_people` in config.json + BlackHole + the ears helper (docs/CALLS.md) | `"call_people": []` | `donna/calls.py`, `facetime.py`, `ears/` |
| Instagram DMs / feed | `"instagram": true` + `instagram_account` (docs/INSTAGRAM.md) | `"instagram": false` (default) | `donna/instagram.py`, `_ig_web.py` |
| AJAP job applier | `"ajap_host": true` (default) and a profile in `asset/` (docs/AJAP.md) | `"ajap_host": false` | `ajap/`, `donna/ajap_host.py`, `donna/_ajap_tools.py` |
| Free hosted models for bulk text | keys in `.env` or `python -m donna budget key <provider>` | leave keys empty | `donna/freellm.py` |

`python -m donna onboard` asks about Find My, calls, jobs and Instagram and
writes those switches for you; `python -m donna status` (or texting
Donna "what's connected?") shows what's signed in.

## How a tool reaches Donna

1. A **capability** is a plain Python function `h_<name>(person_id, **args) -> str`
   in `donna/capabilities.py`, registered in the `TOOLS` dict with a
   description and a JSON schema. It returns compact text for the model;
   errors are returned as text too, never raised.
2. `donna/tools.py` turns `TOOLS` into the in-process MCP server `donna` that
   every chat turn gets (`donna/brain.py`, Claude Agent SDK
   `create_sdk_mcp_server`). Background tasks get the same tools plus the
   `donna_task` server (`set_title`, `report_progress`, `add_artifact`, ...).
3. Tools that reach other people go through approval: add the name to
   `GATED` (or extend `needs_approval`) so Donna asks the owner first.
4. If the service needs a sign-in, raise/return the sign-in error the
   existing capabilities use; `donna/signin.py` then asks the person by text
   and replays the request after they log in.

## Example: adding Canvas LMS

Canvas isn't built in yet; this is the path (Brightspace is the model to copy):

1. `donna/_cap_canvas.py`: a small client (`requests`) for the Canvas REST
   API with a personal access token, e.g. `GET /api/v1/users/self/todo` and
   `GET /api/v1/courses/:id/assignments`. Keep tokens out of the repo: read
   `CANVAS_TOKEN` from the environment (`.env`) or store it under
   `data/donna/<id>/secrets/` (git-ignored, `chmod 600`).
2. Settings: add `canvas_url: str = ""` to `donna/settings.py` and to
   `config/config.example.json`.
3. Capabilities: `h_canvas_upcoming(person_id, days=7)` in
   `donna/capabilities.py`, registered in `TOOLS`, returning a short list of
   due items. Return a helpful message (not an exception) when `canvas_url`
   is empty.
4. Proactive loop (optional): add the upcoming items to the morning facts in
   `donna/proactive.py` the way Brightspace due dates are added.
5. Tests: `tests/test_donna_canvas.py` with a fake HTTP layer (no network in
   tests). Run `python -m pytest -q`.
6. Onboarding: ask for the URL in `donna/onboard.py` and add a line here.

The same five steps work for any service (Todoist, Notion, Slack, Home
Assistant, ...): a `_cap_*.py` client, a setting, a registered capability, an
optional proactive hook and tests.
