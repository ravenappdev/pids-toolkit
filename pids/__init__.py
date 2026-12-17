"""Offline toolkit for a pipeline intrusion detection proof of concept.

Records a controller's signal read-only, works out its format, turns it into a waterfall,
lines it up with the alarm list, and trains and times a genuine-versus-nuisance model.
Everything runs on one desktop with no internet and talks only to plant addresses.
"""

__version__ = "0.2.0"


def say(text: str) -> None:
    """Progress, a line at a time, seen at once even when the output goes to a file."""
    print(text, flush=True)
