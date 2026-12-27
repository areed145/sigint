"""Who a request is from, settled the way every piece of Ops OS settles it (relay's decision record 6).

Three ways in, checked in this order:

* **a caller's own token**, for an agent or a service: it says who they are and what they may do.
* **the shared key**, ``SIGINT_API_KEY``, which says nothing about who is asking. The request names itself and Sigint takes
  its word for it. Once ``sign_in`` is on, the shared key may only read.
* **a person's sign-in**: an ID token from an OpenID Connect provider, checked here against the provider's published keys.

The callers and the provider are in the file that ``SIGINT_ACCESS`` names. With no file and no
key, everything is open and names are taken as given.
"""

from __future__ import annotations

import hmac
import http.client
import json
import logging
import os
import re
import threading
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

log = logging.getLogger("sigint.service")

ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"]
LEEWAY = 30.0  # seconds that two clocks may differ
FRESH = 3600.0  # how old the provider's keys may get, so one it has withdrawn stops working
REFETCH = 60.0  # between two reads of them, so a token naming an unknown key can't make every request wait for one
RETRY = 5.0  # the same after a read that failed


class ActorKind(StrEnum):
    PERSON = "person"
    AGENT = "agent"
    SERVICE = "service"

    @classmethod
    def of(cls, name: str) -> ActorKind:
        """The kind a name declares by its prefix, ``agent:seer`` or ``service:conn``; any other is taken for a person's."""
        prefix = name.strip().lower().partition(":")[0].strip()
        return cls(prefix) if prefix in ("agent", "service") else cls.PERSON


class May(StrEnum):
    WORK = "work"  # label, tune and pause, and keep draft alarms
    SETUP = "setup"  # change what is watched: assets, what a site adds, and which alarms run


class Denied(PermissionError):
    """Someone let in asked for what they may not do."""


class SignInError(ValueError):
    """A token that doesn't prove who someone is."""


class NoKeys(ConnectionError):
    """The provider can't be asked for its keys, so nobody can say whether a sign-in is good."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)  # a value in an error can be a secret


class Caller(_Model):
    """One caller with its own token. The name's prefix says what it is: ``agent:seer``, ``service:conn``, or a person's
    plain name."""

    name: str
    token: str | None = Field(None, description="Its token, normally ${ENV_VAR}; a caller without one can't get in")
    may: list[May] | None = Field(None, description="Default: [work]. [] may only read; setup is only ever given by name")

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("a caller needs a name")
        return v.strip()

    @field_validator("token")
    @classmethod
    def _token(cls, v: str | None) -> str | None:
        """``${NAME}`` is read from the environment, so no secret is in the file.

        It has to be the whole value. With anything around it, that text alone would be the token while the variable is unset.
        """
        if v and (ref := re.fullmatch(r"\$\{(\w+)\}", v.strip())):
            v = os.environ.get(ref[1])
        elif v and "${" in v:
            raise ValueError('a variable has to be the whole value, as in "${NAME}", with nothing around it and no default')
        return v.strip() or None if v else None

    @model_validator(mode="after")
    def _agents_dont_set_up(self) -> Caller:
        if self.may and May.SETUP in self.may and ActorKind.of(self.name) is ActorKind.AGENT:
            raise ValueError(f"{self.name} is an agent, and an agent may only draft an alarm")
        return self


class SignInConfig(_Model):
    """The OpenID Connect provider people sign in with, and how its tokens name them."""

    issuer: str
    audience: list[str] = Field(min_length=1, description="Whose tokens to accept: the client id of Conn")
    name_claim: str = "preferred_username"
    roles_claim: str = "groups"
    roles: dict[str, list[str]] = Field(default_factory=dict)
    setup: list[str] = Field(default_factory=list, description="The roles whose people may also change alarms and setups")
    timeout: float = 5.0


class Access(_Model):
    callers: list[Caller] = Field(default_factory=list)
    sign_in: SignInConfig | None = None

    @property
    def empty(self) -> bool:
        return not (self.callers or self.sign_in)

    @field_validator("callers")
    @classmethod
    def _apart(cls, v: list[Caller]) -> list[Caller]:
        for what, seen in (("name", [c.name for c in v]), ("token", [c.token for c in v if c.token])):
            if len(set(seen)) != len(seen):
                raise ValueError(f"two callers have the same {what}")
        return v

    @classmethod
    def load(cls, path: str | None = None) -> Access:
        """The file at ``path``, else at ``$SIGINT_ACCESS``, else nobody in particular."""
        path = path or os.environ.get("SIGINT_ACCESS")
        if not path:
            return cls()
        import yaml

        return cls.model_validate(yaml.safe_load(Path(path).read_text()) or {})


@dataclass(frozen=True)
class Actor:
    """Who a request is from. ``name`` is None when only the shared key (or nothing) vouches for it."""

    name: str | None
    may: frozenset[May]

    def named(self, given: str | None) -> str:
        """The name to record. A verified caller is itself and can't act as anyone else."""
        given = (given or "").strip()
        if self.name is None:
            return given or "api"
        if given and given != self.name:
            raise Denied(f"this token is {self.name}'s, so it can't act as {given}")
        return self.name

    def needs(self, right: May) -> None:
        if right in self.may:
            return
        if self.name is None:
            raise Denied("the shared key may only read once sign-in is on: sign in, or use your own token")
        if right is May.SETUP and May.WORK in self.may:
            raise Denied(f"{self.name} may not change what is watched: that takes a caller with "
                         "may: [work, setup], or a role in sign_in.setup")
        if self.may:
            raise Denied(f"{self.name} may only set sites up: this takes a caller with may: [work, setup]")
        raise Denied(f"{self.name} may only read")

    def changes_monitors(self) -> None:
        """Refuse whoever may not change a monitor. An agent may not: the monitors behind a site's alarms are kept with all the
        others, and one refitted or removed would leave an alarm that says it is on and never goes off."""
        self.needs(May.WORK)
        if self.is_agent:
            raise Denied(f"{self.name} is an agent, and what is watched is a person's to change")

    @property
    def is_agent(self) -> bool:
        return self.name is not None and ActorKind.of(self.name) is ActorKind.AGENT


ANYONE = Actor(None, frozenset(May))
READER = Actor(None, frozenset())


def _get(url: str, timeout: float) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


class SignIn:
    """Checks people's tokens against their provider's published keys, which it fetches once and keeps."""

    def __init__(self, cfg: SignInConfig, get: Callable[[str, float], Any] = _get) -> None:
        try:
            import jwt
        except ImportError as e:
            raise ValueError("sign_in needs PyJWT: pip install 'sigint-ops[service]'") from e
        self.cfg, self._get, self._jwt = cfg, get, jwt
        self._keys: dict[str | None, Any] = {}
        self._read = self._next = float("-inf")
        self._failed = False
        self._lock = threading.Lock()

    def _fetch(self) -> None:
        base = self.cfg.issuer.rstrip("/")
        doc = self._get(f"{base}/.well-known/openid-configuration", self.cfg.timeout)
        if str(doc.get("issuer", "")).rstrip("/") != base:
            raise ValueError(f"it calls itself {doc.get('issuer')!r}")
        keys: dict[str | None, Any] = {}
        for raw in self._get(doc["jwks_uri"], self.cfg.timeout)["keys"]:
            try:
                keys[raw.get("kid")] = self._jwt.PyJWK(raw)
            except self._jwt.PyJWTError:  # a kind of key this library doesn't know; the others still work
                log.info("skipped the sign-in key %s", raw.get("kid"))
        self._keys = keys

    def _key(self, kid: str | None) -> Any:
        # A key already here never waits for a provider that is slow or down.
        if (key := self._keys.get(kid)) and (self._lock.locked() or time.monotonic() - self._read < FRESH):
            return key
        with self._lock:
            now = time.monotonic()
            if now >= self._next and (kid not in self._keys or now - self._read >= FRESH):
                try:
                    self._fetch()
                    self._read = time.monotonic()
                    self._next, self._failed = self._read + REFETCH, False
                except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError) as e:
                    self._next, self._failed = time.monotonic() + RETRY, True
                    log.warning("can't read the sign-in keys of %s: %s", self.cfg.issuer, e)
        if key := self._keys.get(kid):
            return key
        if self._failed:
            raise NoKeys(f"can't check a sign-in: {self.cfg.issuer} did not give its keys")
        raise SignInError("it is signed with a key the provider doesn't have")

    def person(self, token: str) -> Actor:
        try:
            key = self._key(self._jwt.get_unverified_header(token).get("kid"))
            claims = self._jwt.decode(token, key, algorithms=ALGORITHMS, audience=self.cfg.audience, leeway=LEEWAY,
                                      options={"require": ["exp", "iat", "iss", "aud", "sub"], "verify_iss": False})
        except self._jwt.PyJWTError as e:
            raise SignInError(str(e)) from e
        if str(claims["iss"]).rstrip("/") != self.cfg.issuer.rstrip("/"):
            raise SignInError("another provider issued it")
        # A token an app got for itself, not for a person, names no one.
        name = claims.get(self.cfg.name_claim)
        if not isinstance(name, str) or not name.strip():
            raise SignInError(f"it has no {self.cfg.name_claim}, so it isn't a person's")
        if ActorKind.of(name) is not ActorKind.PERSON:
            raise SignInError(f"{name!r} is not a name a person can have here")
        groups = claims.get(self.cfg.roles_claim) or []
        roles = {r for g in (groups if isinstance(groups, list) else [groups]) for r in self.cfg.roles.get(str(g), [str(g)])}
        return Actor(name.strip(), frozenset(May if roles & set(self.cfg.setup) else [May.WORK]))


def same(given: str | None, key: str | None) -> bool:
    return bool(given and key) and hmac.compare_digest(str(given).encode(), str(key).encode())


class Door:
    """Lets a request in and says who it is from."""

    def __init__(self, access: Access | None = None, get: Callable[[str, float], Any] = _get) -> None:
        self.callers = access.callers if access else []
        self.sign_in = SignIn(access.sign_in, get) if access and access.sign_in else None
        for c in self.callers:
            if not c.token:
                log.warning("%s has no token set, so it can't get in", c.name)

    @property
    def key(self) -> str | None:
        return os.environ.get("SIGINT_API_KEY") or None

    @property
    def open(self) -> bool:
        return not (self.key or self.callers or self.sign_in)

    def who(self, *given: str | None) -> Actor | None:
        """Who sent these keys and tokens, or None when none of them is good. :class:`SignInError` says why a sign-in isn't."""
        if self.open:
            return ANYONE
        got = [g for g in given if g]
        for g in got:
            for c in self.callers:
                if same(g, c.token):
                    return Actor(c.name, frozenset([May.WORK] if c.may is None else c.may))
        if any(same(g, self.key) for g in got):
            return READER if self.sign_in else ANYONE
        if self.sign_in and got:
            return self.sign_in.person(got[-1])
        return None


def bearer(authorization: str | None) -> str | None:
    if authorization and authorization[:7].lower() == "bearer ":
        return authorization[7:].strip()
    return None


def asking(request: Request, x_api_key: str | None = Header(default=None),
           authorization: str | None = Header(default=None)) -> Actor:
    """Whoever this request is from: 401 when nothing in it lets them in."""
    door: Door = request.app.state.door
    try:
        who = door.who(x_api_key, bearer(authorization))
    except SignInError as e:
        raise HTTPException(401, f"this sign-in was not accepted: {e}") from e
    except NoKeys as e:
        raise HTTPException(503, str(e)) from e
    if who is None:
        raise HTTPException(401, "invalid or missing X-API-Key")
    return who


def _needs(right: May) -> Callable[[Actor], Actor]:
    def check(who: Actor = Depends(asking)) -> Actor:  # noqa: B008
        try:
            who.needs(right)
        except Denied as e:
            raise HTTPException(403, str(e)) from e
        return who

    return check


# What a route asks for: anyone let in, someone who may change something, or someone who may change what is
# watched.
working, setting_up = _needs(May.WORK), _needs(May.SETUP)
Reader = Annotated[Actor, Depends(asking)]
Worker, Installer = Annotated[Actor, Depends(working)], Annotated[Actor, Depends(setting_up)]
