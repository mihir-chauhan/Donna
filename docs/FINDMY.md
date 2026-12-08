# Live location from Find My

`my_location` tells Donna where a person is right now. It reads the People list
in the Find My app on Donna's Mac through the macOS Accessibility API
(`donna/_cap_findmy.py`). There are no screenshots and nothing leaves the Mac.
The Find My cache files cannot be used: they have been encrypted since macOS
14.4.

`get_weather`, `places_search`, `directions` and a "near me" `web_search` use
the live location when no place is given, and every result says which location
was used. Donna never guesses: when the live location is paused, older than 2
hours, or cannot be read, she says so and uses the saved default instead.

Find My is optional. With no Find My name set up for a person, "near me" just
uses the saved default.

## Setup (once)

1. On the person's iPhone: Find My, Me, turn Share My Location on, and set My
   Location to This iPhone. Then People, +, Share My Location with Donna's
   Apple ID (the one signed in on her Mac), Share Indefinitely.
2. On Donna's Mac: System Settings, Privacy & Security, Accessibility, and
   allow the Python Donna runs as (the `python3` from the repo's `.venv`).
   Keep Find My open. Its window can sit behind others. If it is closed or
   shows a stale "Paused", Donna starts it in the background without taking
   focus (at most one restart every 30 minutes) and dismisses its onboarding
   sheets.
3. Check it:

   ```
   .venv/bin/python -m donna findmy --dump
   ```

## Whose name is looked up

Donna looks the person up in the People list by name. Set it in
`data/donna/people.json`:

```json
{"version": 1, "owner": "alex", "people": [
  {"id": "alex", "name": "Alex", "contact": "Alex Rivera",
   "calendar": "outlook", "findmy_name": "Alex Rivera"},
  {"id": "me", "name": "Sam", "contact": "Sam Lee", "calendar": "google"}
]}
```

- `findmy_name` is the name Find My shows for that person.
- For the owner, if `findmy_name` is missing, Donna uses their Contacts name
  (`contact`). Other people have no default: without `findmy_name` they have no
  live location.
- `python -m donna onboard` writes this file. You can edit it by hand.

Per-person preferences live in `data/donna/<id>/prefs.json`:

- `findmy_name`: overrides the name for that person.
- `findmy_off`: set to `true` to turn Find My off for that person.
- `location`: the person's saved default place. Donna sets it with her
  `set_location` tool when someone says "I'm at ...".

## Command line

```
python -m donna findmy                      # the owner
python -m donna findmy --person sam         # another person by id
python -m donna findmy --name "Name"        # a name as shown in Find My
python -m donna findmy --dump               # print every text in Find My's window
```

It prints whether Accessibility is granted and Find My is running, then the
person's place, how fresh it is, and whether it is usable for "near me". Use
`--dump` to see what the Accessibility tree holds when parsing fails.

## How "near me" is resolved

1. An explicit place in the request always wins.
2. Otherwise the live Find My location is used when it is fresh (under 2
   hours). If it only gives a city and the person is within 0.2 miles of
   Donna's Mac, the Mac's place is used for precision. If it is a city that
   matches the person's saved `location`, the saved spot is used for precision.
3. If there is no live fix (paused, too old, Find My unreadable, or
   `findmy_off`), the saved default is used, and the answer says why.

The saved default is, in order, the person's `location` pref, then
`settings.home_location` in `data/donna/config.json`:

```json
"home_location": {"name": "City Library, Springfield, IL", "lat": 39.8, "lon": -89.65}
```

The environment variable `DONNA_HOME_LOCATION="name;lat;lon"` overrides
`home_location`, for example `DONNA_HOME_LOCATION="City Library, Springfield, IL;39.8;-89.65"`.
`python -m donna onboard` asks for it. Weather, places and directions fall
back to this default. A "near me" `web_search` only uses the `location` pref;
with none saved it asks the person where they are.

## Tests

Tests never touch the real app: `DONNA_FINDMY=0` (set in `tests/conftest.py`)
turns Find My off.
