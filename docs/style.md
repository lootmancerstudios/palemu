# Palemu code style

How Palemu's code is written. New code follows it; old code is brought to it a module at a
time, without changing what it does.

## Shape
- One job per module. A module that does two things becomes two.
- Functions stay short: about 40 lines, 60 at most. Past that, name the steps and split them out.
- Classes hold state; plain functions hold logic that needs none. A big class is built from
  mixins, one per job (see `palemu/session/proxy/session.py`).

## Names
- Say what a thing is, in plain words: `fill_area`, `monitor_mode`, `centre_offset`.
- Booleans read as yes/no questions: `framed`, `is_turned`.
- Private helpers start with `_`. Wayland object ids end in their role where it helps:
  `toplevel`, `xdg_surface`, `viewport`.
- British spelling in prose and names (`centre`, `colour`), as in the rest of the project.

## Types and docs
- Type hints on every function's parameters and return value.
- A docstring on every module and class, and on any function whose name doesn't say it all.
  The first line is a short sentence; what follows explains why, not what.
- Comments explain why the code is the way it is: the Wayland or Android behaviour it works
  around, the case it covers. Never what the next line obviously does.

## Behaviour
- Fail closed where security is involved: refuse, don't fall back to something weaker.
- Handlers on the message path fail open: a bug must never cost the user their window.
- Constants get a name and a comment with their unit and where the number comes from.

## Tests
- Every change keeps `python3 -m unittest discover -s tests/unit -t .` passing.
- A behaviour fix comes with a test that fails without it.
