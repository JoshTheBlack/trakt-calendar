"""At-rest encryption for the instance's stored secrets.

Fernet (AES-128-CBC + HMAC-SHA256) from the `cryptography` package: authenticated,
versioned, and not hand-rolled. The key lives ONLY in the ENCRYPTION_KEY
environment variable and is never written to disk by this app — that off-disk
placement is the whole point, since a key sitting next to the database file would
leak with it in a backup or snapshot.

Two storage-facing operations, seal() and open_(), sit between the rest of the app
and the DB. A sealed value is tagged `enc:v1:` so that sealed and legacy-plaintext
rows can coexist in the same column with no flag-day cutover, and so a later
scheme can be told apart.

ROTATION: ENCRYPTION_KEY_PREVIOUS holds the keys being retired — one, or several
separated by commas. Values open under ENCRYPTION_KEY or any of them (MultiFernet,
trying the current key first), and seal() always uses ENCRYPTION_KEY alone. The
re-seal pass (app/auth/key_rotation.py) then rewrites every value a previous key
sealed under the current one, and once nothing needs a previous key the operator
removes the variable. A previous key that equals the current one, or an earlier
previous one, is ignored with a warning. Previous keys with NO current key refuse
to start (InvalidKeyError): that is a current key forgotten mid-rotation, and
running would read with the old key while storing every new secret in the clear.

THE TAG STAYS `enc:v1:` THROUGH A ROTATION. It names the FORMAT — `enc:v1:` and a
Fernet token — and a Fernet token has the same format under any key. A v2 tag
would give one column two spellings that every reader and every `LIKE 'enc:v1:%'`
must know for good, and would still not say WHICH key sealed a value; only a key
id would, and that puts a fingerprint of the key into the database it protects.
Which key opens a value is found by trying the current key alone (`standing`) —
microseconds a value, over a few hundred values at most.

Enabled vs. not: with no key in the environment, seal() and open_() are
pass-throughs and every value is stored and served as plaintext, exactly as before
encryption existed. That is a deliberate opt-out state — distinct from a key that
IS set but malformed, which raises InvalidKeyError so startup fails fast with an
actionable message instead of silently degrading to plaintext.

open_() degradation rules — a correctness point, not a nicety:
  None                    -> None
  not `enc:v1:`-prefixed    -> returned unchanged (a legacy plaintext row)
  sealed, but NO key set    -> the key was removed. Treated as UNSET (returns None)
                              rather than returning ciphertext, so the app fails
                              OPEN — a provider is never handed `enc:v1:...` — and
                              the operator restores the key to get the value back.
                              Read-only: the ciphertext in the DB is untouched and
                              returns the moment the key is back.
  sealed, but NO CONFIGURED -> raises SealedButWrongKey (loud). Neither the current
  key opens it                key nor any previous one decrypts it: a rotated or
                              mistyped key must never be mistaken for "unset" or
                              silently return garbage.
The split between "no key at all" (fail open) and "keys that do not decrypt"
(fail loud) is what makes the fail-open promise safe: an operator who removed the
key recovers by putting it back, while one who replaced it with the wrong key is
stopped loudly instead of losing data to a value that reads as blank.

THE LOUD HALF IS THE CANARY'S TO RAISE, NOT EVERY READER'S. A wrong key is
caught once, at start, by the key-health canary (app/auth/encryption_flow.py),
which gates the whole app to the recovery screen before any page reads a secret.
What can still reach a reader past a healthy canary is ONE value no configured
key opens — a value sealed under a key older than the previous one, which a
rotation leaves byte for byte and the operator's panel counts. Raising there
took every page down with a 500 (the settings load opens every stored secret on
every request), so the app's readers ask `readable`, which reads that value as
UNSET exactly as a missing key does: the ciphertext stays in its row, nothing is
written back over it (no reader writes a value it could not open), and it opens
again the moment its key is configured. `open_` stays loud for the callers that
must tell the two apart — the canary itself, and the few that already catch it.

DERIVED KEYS (`derived_key`) come from the CURRENT key alone, and a previous key's
are not honoured for a grace window. A rotation is usually made because the old
key may have been seen, and accepting tokens signed under keys derived from it
would keep that key good for forgery for as long as the rotation lasts. What a
viewer notices once, after the restart that brings the new key: an Undo offered
before it says it cannot undo, a two-press confirmation asks again, and a dead
picture draws its static fallback once.

Empty string vs None are kept distinct throughout: "" is a real (if empty) stored
value and seals/opens to "", never collapsing to None.
"""
from __future__ import annotations

import base64
import enum
import hashlib
import hmac
import logging
import os
from dataclasses import dataclass, field

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

logger = logging.getLogger(__name__)

ENV_VAR = "ENCRYPTION_KEY"
# The keys being retired, read for opening only — see "ROTATION" above.
PREVIOUS_ENV_VAR = "ENCRYPTION_KEY_PREVIOUS"

# Marks a value as sealed by this module and stamps the scheme version. Present so
# sealed and plaintext rows coexist and a future scheme can be told apart.
PREFIX = "enc:v1:"

# What the operator is told to run for a key, wherever a key is asked for.
GENERATE_COMMAND = ('python -c "from cryptography.fernet import Fernet; '
                    'print(Fernet.generate_key().decode())"')


class SecretsBoxError(Exception):
    """Base for the errors this module raises."""


class InvalidKeyError(SecretsBoxError):
    """ENCRYPTION_KEY or ENCRYPTION_KEY_PREVIOUS is set but cannot be used — a
    malformed key, or previous keys with no current one.

    Raised eagerly so a mistyped or truncated key stops the app at startup with a
    clear message, rather than being mistaken for the no-key opt-out and quietly
    storing everything in the clear."""


class SealedButWrongKey(SecretsBoxError):
    """A value is sealed but no configured key decrypts it.

    Signals a rotated or mistyped key, which must fail loudly: returning it as
    "unset" would let a re-save overwrite a value the correct key could still
    recover."""


class Standing(enum.Enum):
    """Which configured key opens a stored value (`standing`)."""
    NOT_SEALED = "not_sealed"      # None, or legacy plaintext
    CURRENT = "current"            # ENCRYPTION_KEY opens it
    PREVIOUS = "previous"          # only a key in ENCRYPTION_KEY_PREVIOUS does
    NO_KEY_OPENS = "no_key_opens"  # sealed, and nothing configured opens it


@dataclass(frozen=True)
class _Keys:
    """What the environment configured, read once (`_keys`)."""
    current: Fernet
    every: MultiFernet       # current first, so encrypting uses the current key
    previous_count: int      # distinct previous keys, duplicates dropped
    duplicates_ignored: int  # previous keys equal to the current or an earlier one
    # The current key's bytes, for `derived_key` — and never in a repr, so an
    # exception or a log line that prints this object cannot print the key.
    raw: bytes = field(repr=False)


# Cached across calls: the configured keys, or None when ENCRYPTION_KEY is
# absent/blank (the opt-out state). `_loaded` distinguishes "not read yet" from
# "read, and there is no key", so a genuine no-key state is cached instead of
# re-parsing the environment on every seal/open.
_cached: _Keys | None = None
_loaded: bool = False
# The keys derived so far, by purpose (`derived_key`).
_derived: dict[str, bytes] = {}


def reset_cache() -> None:
    """Forget the cached keys so the next call re-reads the environment.

    The running app reads its keys once at process start and never changes them,
    so this exists for tests (and any code that mutates the env in-process) to
    pick up a new value without a restart."""
    global _cached, _loaded
    _cached = None
    _loaded = False
    _derived.clear()


def _fernet_from(text: str, where: str) -> tuple[Fernet, bytes]:
    """`text` as a Fernet and its raw bytes, or InvalidKeyError naming `where` —
    the variable and, for a list, the entry's place in it, never the value."""
    try:
        return Fernet(text), base64.urlsafe_b64decode(text)
    except (ValueError, TypeError) as exc:
        # Distinct from "no key": the operator meant to configure a key but the
        # value can't be used, so refuse to run rather than silently fall back to
        # plaintext under a key they think is protecting them.
        raise InvalidKeyError(
            f"{where} is set but is not a valid Fernet key. Generate one with "
            f"`{GENERATE_COMMAND}`, or unset {ENV_VAR} to leave secrets stored "
            "as plaintext."
        ) from exc


def _configured_texts() -> tuple[str, list[str]]:
    """The current key's text and the previous keys' texts, as the environment
    spells them (stripped, blanks dropped) — not yet validated."""
    previous = [part.strip() for part in os.environ.get(PREVIOUS_ENV_VAR, "").split(",")
                if part.strip()]
    return os.environ.get(ENV_VAR, "").strip(), previous


def redacted(text: str) -> str:
    """`text` with every spelling of every configured key replaced by a marker.

    FOR TEXT THAT IS LOGGED WITHOUT HAVING BEEN WRITTEN BY THIS APP — a traceback
    from a failure nobody foresaw (key_rotation.reseal_at_startup). Nothing here
    puts a key into a message, but a traceback carries every chained exception's
    text, and a bug can format anything it holds. So each key is looked for as the
    environment spells it, as its bytes in either base64 alphabet, in hex and in
    Python's bytes repr, and the same for the halves Fernet splits it into (the
    signing and the encryption key). Read from the environment rather than the
    cache, so it holds however far loading the keys got."""
    current, previous = _configured_texts()
    spellings: set[str] = set()
    for key_text in filter(None, (current, *previous)):
        spellings.add(key_text)
        try:
            raw = base64.urlsafe_b64decode(key_text)
        except (ValueError, TypeError):
            continue
        for piece in (raw, raw[:16], raw[16:]):
            if not piece:
                continue
            spellings.update({
                base64.urlsafe_b64encode(piece).decode("ascii").rstrip("="),
                base64.b64encode(piece).decode("ascii").rstrip("="),
                piece.hex(),
                repr(piece)[2:-1],
            })
    # Longest first, so a whole key is replaced before one of its halves is.
    for spelling in sorted(spellings, key=len, reverse=True):
        text = text.replace(spelling, "[key redacted]")
    return text


def _read_environment() -> _Keys | None:
    """The configured keys from the environment, validated; None for no key."""
    current_text, previous_texts = _configured_texts()
    if not current_text:
        if previous_texts:
            raise InvalidKeyError(
                f"{PREVIOUS_ENV_VAR} is set but {ENV_VAR} is not. A rotation needs the "
                f"NEW key in {ENV_VAR} and the old one in {PREVIOUS_ENV_VAR}; without a "
                "current key every new secret would be stored in the clear. Set "
                f"{ENV_VAR}, or unset {PREVIOUS_ENV_VAR}."
            )
        return None
    current, raw = _fernet_from(current_text, ENV_VAR)
    seen = {raw}
    previous: list[Fernet] = []
    duplicates = 0
    for place, text in enumerate(previous_texts, start=1):
        fernet, key_bytes = _fernet_from(text, f"{PREVIOUS_ENV_VAR} (entry {place})")
        if key_bytes in seen:
            duplicates += 1
            continue
        seen.add(key_bytes)
        previous.append(fernet)
    if duplicates:
        logger.warning(
            "%s holds %d key(s) equal to %s or to an earlier entry; ignored.",
            PREVIOUS_ENV_VAR, duplicates, ENV_VAR)
    return _Keys(current=current, every=MultiFernet([current, *previous]),
                 previous_count=len(previous), duplicates_ignored=duplicates, raw=raw)


def _keys() -> _Keys | None:
    """The configured keys, or None when no key is set — read once and cached. A
    present-but-unusable configuration raises InvalidKeyError every time it is
    asked, so it can never be cached as the no-key opt-out."""
    global _cached, _loaded
    if not _loaded:
        _cached = _read_environment()
        _loaded = True
    return _cached


def derived_key(purpose: str) -> bytes | None:
    """A key of its own for `purpose`, derived from ENCRYPTION_KEY — or None when
    no key is set.

    FOR A JOB THAT NEEDS A SECRET WHICH SURVIVES A RESTART but is not sealing a
    stored value: signing a short-lived token a page carries
    (app/metadata/pictures.py). DERIVED, NEVER THE KEY ITSELF: HMAC-SHA256 of the
    purpose under the configured key, so what the job publishes — a signature in
    every page — is made under a key that says nothing about the one sealing the
    secrets, and no two purposes share a key. Off disk, like the key it comes
    from; a changed key changes it, and a previous key's are not honoured (the
    module docstring says why and what a viewer notices)."""
    keys = _keys()
    if keys is None:
        return None
    found = _derived.get(purpose)
    if found is None:
        found = _derived[purpose] = hmac.new(keys.raw, purpose.encode("utf-8"),
                                             hashlib.sha256).digest()
    return found


def is_enabled() -> bool:
    """True when a valid key is configured and secrets will be sealed at rest.
    Raises InvalidKeyError for a configuration that cannot be used, which is how
    startup refuses one (app/main.py asks this first)."""
    return _keys() is not None


def rotating() -> bool:
    """True when ENCRYPTION_KEY_PREVIOUS names at least one key other than the
    current one — a rotation is configured."""
    keys = _keys()
    return keys is not None and keys.previous_count > 0


def duplicates_ignored() -> int:
    """How many ENCRYPTION_KEY_PREVIOUS entries were ignored as duplicates."""
    keys = _keys()
    return keys.duplicates_ignored if keys is not None else 0


def seal(plaintext: str | None) -> str | None:
    """Encrypt `plaintext` for storage under the CURRENT key, or pass it through
    when no key is set.

    None stays None. With no key configured the value is returned unchanged, so
    the DB simply holds plaintext exactly as it did before encryption existed.
    Otherwise returns `enc:v1:` + the Fernet token, which open_() reverses. An
    empty string is a real value and seals to a token, not to None."""
    if plaintext is None:
        return None
    keys = _keys()
    if keys is None:
        return plaintext
    token = keys.current.encrypt(plaintext.encode("utf-8")).decode("ascii")
    return PREFIX + token


def _token(stored: str) -> bytes:
    return stored[len(PREFIX):].encode("ascii")


def _wrong_key() -> SealedButWrongKey:
    # A key is set but none configured opens this value: it is the wrong/rotated
    # key. Fail loud — treating it as "unset" would invite a re-save that
    # overwrites a value the original key could still recover.
    return SealedButWrongKey(
        f"A stored secret is encrypted with a key that is neither {ENV_VAR} nor any "
        f"key in {PREVIOUS_ENV_VAR}. If you just changed {ENV_VAR}, add the old key "
        f"as {PREVIOUS_ENV_VAR} and restart; otherwise restore the original key, or "
        "run the encrypted-secrets reset to discard the unrecoverable values.")


def open_(stored: str | None) -> str | None:
    """Decrypt a stored value, honoring the coexistence and fail-open/loud rules.

    See the module docstring for the full case table. In short: None -> None;
    an unprefixed value is legacy plaintext and returned as-is; a sealed value with
    no key configured returns None (fail open, so ciphertext never reaches a
    provider and the value comes back when the key is restored); a sealed value no
    configured key can decrypt raises SealedButWrongKey (fail loud)."""
    if stored is None:
        return None
    if not stored.startswith(PREFIX):
        return stored
    keys = _keys()
    if keys is None:
        # Sealed, but the key is gone. Do NOT return the ciphertext; report the
        # value as unset so the app degrades to "re-link / re-enter" instead of
        # shipping `enc:v1:...` to a provider. The row is left intact and reads
        # correctly again the moment ENCRYPTION_KEY is restored.
        return None
    try:
        return keys.every.decrypt(_token(stored)).decode("utf-8")
    except InvalidToken as exc:
        raise _wrong_key() from exc


def readable(stored: str | None) -> str | None:
    """What a reader may use: `open_`'s answer, except that a value no configured
    key opens reads as UNSET (None) rather than raising — see "THE LOUD HALF IS
    THE CANARY'S" above for why a reader past a healthy canary must degrade."""
    try:
        return open_(stored)
    except SealedButWrongKey:
        return None


def standing(stored: str | None) -> Standing:
    """Which configured key opens `stored` — what the re-seal pass and the
    operator's count read. With no key configured every sealed value is
    NO_KEY_OPENS, which is literally so."""
    if stored is None or not stored.startswith(PREFIX):
        return Standing.NOT_SEALED
    keys = _keys()
    if keys is None:
        return Standing.NO_KEY_OPENS
    token = _token(stored)
    try:
        keys.current.decrypt(token)
        return Standing.CURRENT
    except InvalidToken:
        pass
    try:
        keys.every.decrypt(token)
        return Standing.PREVIOUS
    except InvalidToken:
        return Standing.NO_KEY_OPENS


def resealed(stored: str) -> str:
    """`stored` sealed again under the current key, with the same plaintext and
    the same Fernet timestamp (MultiFernet.rotate). Raises SealedButWrongKey when
    no configured key opens it, and ValueError for a value that is not sealed or
    with no key configured — the re-seal pass asks `standing` first."""
    keys = _keys()
    if keys is None or not stored.startswith(PREFIX):
        raise ValueError("only a sealed value is resealed, and only under a key")
    try:
        return PREFIX + keys.every.rotate(_token(stored)).decode("ascii")
    except InvalidToken as exc:
        raise _wrong_key() from exc


def plaintext_storage_warning(unsealed_present: bool) -> str | None:
    """The one-line warning to surface at startup when something is stored in
    the clear right now.

    Takes the ANSWER (is any row actually unsealed?), not is_enabled(), because
    a key can be configured without every row being sealed under it yet — the
    seal-in-place backfill runs on the admin's confirmation, not the instant a
    key lands in the environment. Gating this on is_enabled() alone would
    silence the warning the moment a key is set, even though the existing rows
    are still plaintext until that backfill actually runs — exactly the window
    this warning exists to cover. The caller checks the real rows for the
    `enc:v1:` prefix, so this module still needs no DB import."""
    if unsealed_present:
        return (
            f"Secrets are stored UNENCRYPTED in the database. Set {ENV_VAR} to a "
            "Fernet key and enable at-rest encryption to protect them in backups "
            "and snapshots."
        )
    return None
