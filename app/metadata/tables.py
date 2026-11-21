"""The title store's tables, named once.

ONE ROW PER TITLE, PER SEASON AND PER EPISODE (`TITLES`, `SEASONS`, `EPISODES`),
each holding every service's facts side by side in a column group per service
(app/metadata/groups.py), with `SERVICE_IDS` saying which title each of a
service's own ids names and `ALIASES` the keys a title used to have. Every SQL
string that names one of them names it through here, so the store's tables are
spelled in exactly one place.
"""
from __future__ import annotations

TITLES = "titles"
SEASONS = "seasons"
EPISODES = "episodes"
SERVICE_IDS = "service_ids"
ALIASES = "title_aliases"
