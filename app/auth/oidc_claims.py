"""What the identity provider's claims decide here, and nothing else does.

Two of the operator's settings read a group claim: the ALLOWED GROUP, which
narrows who may create an account without an invite, and the ADMINISTRATOR
GROUP, which makes its members administrators. Both decide from ONE claim (the
"Group claim" setting, default `groups`), read ONLY from the validated ID token
or — where the token does not carry it — the userinfo answer whose `sub` matched
the token's (app/auth/oidc.py's fetch_userinfo). Never from the token
endpoint's answer, the access token, a header, or anything a browser sent:
`Groups` below is built by `read_groups` alone, from those two claim sets.

MATCHING IS EXACT. The configured name and a group the claim states are equal
strings or they are not: no case folding, no prefix, no path. "admins" is not
"Admins", and "/admins" (Keycloak's group-path form) is its own name.

AN UNREADABLE CLAIM DECIDES NOTHING, BOTH WAYS. When the claim was needed and
neither source could be read (the provider's userinfo down), `known` is False:
nobody registers through the group, nobody is granted administrator — and
nobody is DEMOTED either, because an outage at the provider must not take an
administrator's rights away.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from . import admin, oidc

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Groups:
    """The groups the provider states for this sign-in. `known` False: the
    claim was needed and could not be read; `names` is then empty and means
    nothing."""
    names: frozenset[str]
    known: bool

    def holds(self, group: str) -> bool:
        return self.known and bool(group) and group in self.names


def needs_groups(settings) -> bool:
    """Whether this sign-in has to know the groups at all."""
    return bool(settings.oidc_admin_group.strip()
                or (settings.oidc_open_registration and settings.oidc_allowed_group.strip()))


def read_groups(claim: str, id_token_claims: dict, userinfo_claims: dict | None,
                *, userinfo_read: bool) -> Groups:
    """The groups from the ID token, or else from userinfo. `userinfo_read`
    says whether userinfo answered; when it was asked and did not, a claim the
    ID token lacked is not KNOWN to be empty."""
    from_token = oidc.groups_in(id_token_claims, claim)
    if from_token is not None:
        return Groups(frozenset(from_token), True)
    from_userinfo = oidc.groups_in(userinfo_claims, claim)
    if from_userinfo is not None:
        return Groups(frozenset(from_userinfo), True)
    # Stated nowhere. Read as no groups only where userinfo was read and said
    # nothing either; otherwise not known.
    return Groups(frozenset(), userinfo_read)


def registration_vouched(settings, groups: Groups) -> bool:
    """Whether the provider vouches for somebody unknown here enough to create
    their account without an invite (identities.login_with_provider_identity's
    `vouched`). Off unless the operator turned "Accounts for people <label>
    signs in" on; with an Allowed group set, only its members."""
    if not settings.oidc_open_registration:
        return False
    group = settings.oidc_allowed_group.strip()
    if not group:
        return True
    return groups.holds(group)


async def apply_admin_group(user_id: int, settings, groups: Groups) -> str | None:
    """The administrator group at one sign-in. Nothing when the setting is
    empty or the groups are not known; otherwise admin.set_admin_from_group
    decides and writes. Logged at WARNING by account id and outcome — never a
    group's name or any claim."""
    group = settings.oidc_admin_group.strip()
    if not group or not groups.known:
        return None
    outcome = await admin.set_admin_from_group(user_id, member=groups.holds(group))
    if outcome is not None:
        logger.warning("Single sign-on administrator group: %s for account %s", outcome, user_id)
    return outcome
