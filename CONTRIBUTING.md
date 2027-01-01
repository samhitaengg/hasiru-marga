# Contributing

Thanks for helping. SCCP controls nothing by itself, but people will read
its numbers, so care matters more than speed.

## Setup
```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest
python run_app.py            # http://localhost:8100/console
```
Use a separate environment from any other project, and keep port 8100.

## Good first contributions
* A city pack (`cities/<id>/`) with its own source notes. Do not commit
  safety values that you have not taken from the authority's published
  rules, and say where each came from.
* An adapter for a controller make (`sccp/hal/`), with tests for the
  rejection paths.
* Turn movements, pedestrian phases, persistence, sign-in.

## Rules
* Tests must pass; add a test for any new behaviour. Anything that touches
  the safety gate needs a test that shows the unsafe case being refused.
* No secrets, API keys or personal data in the repository.
* Say plainly in the UI and docs what a number is and where it came from.
  Placeholders are labelled as placeholders.
* Data files need a licence and an attribution note beside them.
* Changes that make a limit looser or skip a check need an explanation in
  the pull request of why it is still safe.

By contributing you agree your work is licensed under Apache-2.0.

## Developer Certificate of Origin

By signing off a commit, you certify the terms of the DCO at
https://developercertificate.org/ . Only submit work you have the right
to contribute under Apache-2.0.

Use `git commit -s -m "Describe your change"` to add your sign-off.
