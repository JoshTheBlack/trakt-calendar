<p align="center">
  <img src="images/distrakkl-mark.svg" width="150" alt="Distrakkl">
</p>

<p align="center">
  <img src="images/distrakkl-wordmark.svg" width="440" alt="Distrakkl">
</p>

<p align="center">
  A self-hosted web app that shows you every new TV show premiering in a given month —
  something Trakt's official site stopped offering after its
  <a href="https://forums.trakt.tv/t/new-trakt-feedback/84794/" target="_blank">V3 redesign</a>.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/license-MIT-e8b545.svg" alt="MIT License">
  <img src="https://img.shields.io/badge/Python-3.11%2B-4fa3e0.svg" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/served%20by-Hypercorn-e0384d.svg" alt="Hypercorn">
</p>

---

## Features

- 📅 Browse premieres for any month, grouped by day
- 📡 **Switchable endpoints** — new shows, season premieres, season finales, all episodes, or movies
- 🔀 **Several sources, one calendar** — Trakt, optionally [Simkl](#simkl--an-optional-second-source), and [TMDB](#tmdb--the-first-describer) for series, season and movie premieres. A title several list is one card; which services show is a tick-box in **🎚️ Filters**, and whose description wins is an order on your **Account** page. Simkl needs no credentials to fill a calendar
- 🔍 **Find a title and jump to it** — search the calendar you're on as you type, or press Enter to also search TMDB (and any service you've linked) for titles your calendar hasn't loaded yet; opening one goes to where it airs
- 🖼️ Rich poster tiles — rating, runtime, network and episode badges, plus language, country and a current-season summary
- 🔍 **Details modal** — overview, every video both services list in one player, and each season's description, cast and episodes with your watched ones marked, plus a link out to each service
- ✅ Mark shows **watching / not watching** — saved to your account, with a one-click filter to hide the ones you're not watching
- 📥 **Add to Sonarr / Radarr / Seerr** — one click per title. Buttons appear only when configured, arrive already marked when the title is in that library, and grey out with a reason when they can't be used. "Add all" adds everything you're watching that month, after confirming
- 🎛️ **Layout options** — poster-on-top or poster-beside cards, stacked or packed days, and a poster-only wall
- 🔗 **Read-only share links** — a shared calendar opens each title's details and shows your watched marks (you can switch that off). Pasted into Discord, Slack or iMessage, a link unfurls into a picture of the month, drawn only from what's already cached so a stranger's link never spends your Trakt budget. The picture's address changes when what it shows does, so a link posted again after the month changed unfurls the new picture rather than the one the chat app already kept
- 🏆 **Rankings boards** — tier-rank shows, films or single seasons by dragging, up to 2,000 titles a board. Add by search, from what you've finished, or from your Trakt ratings; move several at once, restore removals for 30 days, and export an image, Markdown or a backup
- 📈 Tracks premiere counts over time and shows the change since your last visit
- ⚙️ **Everything configured from the UI** — no config files to edit

## Quick start (local)

```bash
python -m venv .venv
# Windows:  .venv\Scripts\activate      macOS/Linux:  source .venv/bin/activate
pip install -r requirements.txt
python run.py            # -> http://localhost:8000
```

The first visit redirects to **/onboarding**, where you create the administrator account.
The session cookie is set up from that browser, so plain HTTP and HTTPS both work with no
configuration, and an existing `data/settings.json` (Trakt token included) is adopted, so an
upgraded instance keeps its data.

Then click **⚙️ Settings** and paste your Trakt **Client ID** and **Access Token** (create
a free API app at [trakt.tv/oauth/applications](https://trakt.tv/oauth/applications)).
That's it — pick a month and browse. Simkl is optional; see
[Simkl — an optional second source](#simkl--an-optional-second-source).

> `run.py` starts the app under Hypercorn with auto-reload. Override `HOST`, `PORT`, or
> set `RELOAD=0` via environment variables.

## Run with Docker

A container image is built and pushed to GHCR on every push to `main`
(see [`.github/workflows/docker-build.yml`](.github/workflows/docker-build.yml)). Mount a
volume so your settings and watch-state persist:

```bash
docker run -p 8000:8000 -v trakt-data:/data ghcr.io/<owner>/trakt-new-shows:latest
```

You can also seed credentials by setting `TRAKT_CLIENT_ID` and `TRAKT_ACCESS_TOKEN` on
first run.

### Keeping a log file

The app logs to the console only. Set `LOG_FILE=1` to also write `logs/app.log` in the data
directory (`/data/logs/app.log` in the container), or any other value for a path of your own.
It rolls over at 10 MB and keeps five old files, so it never passes about 60 MB. `LOG_LEVEL`
(default `INFO`) sets how much is written to both.

### Calendar read workers — `READ_PROCESSES`

The calendar reads its months and days in a few worker processes beside the web process, so
several days loading at once (as a page scrolls) are read side by side instead of one after
another. By default there is one worker per CPU core less one, at most four; each holds
about 100 MB. Set `READ_PROCESSES` to a smaller number on a machine short of memory, or to
`0` to read everything in the web process as earlier versions did.

## Serving over HTTPS

Three settings decide whether the app behaves correctly behind a reverse proxy. All three
have safe production defaults, so a normal HTTPS deployment needs only `public_base_url`.

### `cookie_secure` — set for you at onboarding

Whether the session cookie carries the `Secure` flag and the `__Host-` name prefix.
**Onboarding sets it from the browser that created the admin account**, so you normally
never touch it. To override, edit `data/settings.json` and restart:

| Value | Use it when |
|---|---|
| `always` | Anything reached over HTTPS — Traefik, nginx, Caddy, Cloudflare, a tunnel. |
| `never` | You genuinely serve over plain HTTP: local development, or a LAN-only instance with no TLS. |
| `auto` | You want live scheme detection. Requires `trusted_proxy_ips` to be correct, or it degrades to `never`. |

It is file-only because a wrong value would log you out of the screen that fixes it.

> **If it is ever wrong**, sign-in succeeds and the very next request is anonymous, looping
> back to `/login`. Both `/login` and Settings detect the mismatch and say so.

### `public_base_url` — required for provider login, share links and self-healing posters

The origin people reach this instance on, e.g. `https://shows.example.com` — no path, no
trailing slash. Every absolute URL the app generates is built from it, never from the `Host`
header, and Trakt and Simkl compare the redirect URI byte for byte. Required for "Log in with
Trakt" and public share links; setting it also narrows the same-origin check on mutating
requests to that one origin.

It is also how a poster that won't load comes back to this instance: the image service the
pages draw pictures through sends the browser to `<public base URL>/api/posters/missed`,
which answers with the next service's poster and checks whether the first is really gone —
and if it is, has every service describe the title again, so its current poster is picked up.
Without a public base URL a failing poster still falls back to the next one, but nothing is
checked or looked up again.

**Locked out** (unset, or wrong)? Set the `PUBLIC_BASE_URL` environment variable and restart.
It overrides the saved value — the startup log and the Settings screen both say so while it
does — so save the right value in Settings, then remove the variable and restart. An unusable
value is logged and ignored.

```bash
docker run -p 8000:8000 -v trakt-data:/data \
  -e PUBLIC_BASE_URL=https://shows.example.com \
  ghcr.io/<owner>/trakt-new-shows:latest
```

### Passkeys — needs an https public base URL

A passkey is one more way to sign in to an account that already exists, beside its password
and its Trakt, Simkl or Plex sign-in — not a second factor, and not a way to create an
account. Add one from the Account page's Sign-in tab: it asks for the account's current password first, so
an account made through Trakt, Simkl or Plex sets a password before it can add one. Each
passkey can be renamed or removed there, and the last way into an account can't be removed.

Once a browser has signed in to an account that holds a passkey, its sign-in page leads with
**Sign in with a passkey**; the username and password are one press away under "Use your
password instead", and the Trakt, Simkl and Plex buttons are unchanged. Where the browser
offers it, the username box also lists your passkeys.

Passkeys are made for the public base URL, so they are offered only when it is `https://…`
(or `http://localhost…` for a local install) — the Account page says so otherwise — and only
work at that address, not by a LAN IP. An administrator can see each account's passkeys on
the admin screen and remove one, with the same "this is their only way in" confirmation as
unlinking a service.

Tested in Chrome/Edge (Chromium) and Firefox on Windows. Safari and iOS are untested.

### Single sign-on (OpenID Connect) — your own identity provider

The instance can trust one OpenID Connect provider for signing in: Authentik, Keycloak,
Authelia, Pocket ID, Zitadel or any provider that follows the standard. Its button
("Continue with Single sign-on", or the label you choose) leads the sign-in and register
pages, and an existing account links it from the Account page's Sign-in tab, which asks the
provider who you are even if you are already signed in there.

**At the provider**, create a confidential OAuth2/OpenID client (authorization code flow)
and register the **Redirect URI** that Settings > Single sign-on shows —
`<public base URL>/auth/oidc/callback`. Choose an asymmetric signing key: the app checks ID
tokens with **ES256** (recommended), EdDSA, ES384/512, RS* or PS* (RSA keys of 2048 bits or
more), and never with a shared-secret algorithm (HS256). In Authentik, that means picking a
**Signing Key** on the provider; with none, Authentik signs with the client secret, and the
Test connection button answers "The provider signs with none of the algorithms allowed
here."

**In Settings > Single sign-on**, enter the **Issuer URL** exactly as the provider states it
(Authentik: `https://auth.example.com/application/o/<application slug>/`, trailing slash
included), the client ID and the client secret, then press **Test connection**. It reads the
provider's discovery document, checks the issuer matches, says which signing algorithms both
sides accept and whether pushed authorization requests (PAR) are offered, and tries the
client secret — without saving anything. Saving a change to the provider's settings reads
its discovery again and refuses a configuration that cannot work, saying why. The other
fields:

- **Scopes** — `openid` is always asked for; the default adds `profile`. Add `groups` or
  whatever your provider needs to release a group claim (Authentik's default `profile` scope
  already carries `groups`).
- **Signing algorithms** — which of the above you accept; only those the provider also
  advertises are used.
- **Trusted extra audiences** — client IDs that may appear in an ID token's audience beside
  this one. Leave empty unless your provider adds them.
- **Account page URL** — optional: the provider's own page where people manage how they sign in
  there (adding a passkey, linking another service). Anybody connected to the provider gets a
  **Sign-in options** button to it on their account page; blank draws none. It isn't worked
  out from the issuer because providers keep it in different places — Authentik at its root
  (`https://auth.example.com/`), Keycloak at `https://auth.example.com/realms/<realm>/account`.
  `https://` only.
- **Require pushed authorization requests (PAR)** — PAR is used whenever the provider offers
  it; tick this to refuse sign-in when it does not.
- **Provider CA certificate** — only for a provider whose certificate a private CA signed.
  It is trusted for calls to that provider and nothing else.
- **Accounts for people the provider signs in** — off, a new person needs an invite, as with
  every other way in (signing in without one, they can enter it on the page that says so). On, anybody the provider lets into this application gets an account
  (still waiting for calendar approval as usual) — so restrict the application at the provider,
  or set an **Allowed group**: then only its members get an account without an invite. The
  group is read from the **Group claim** (default `groups`) of the signed ID token, or from the
  provider's userinfo answer when the token leaves it out. It does not stop an existing account
  signing in; limit that at the provider or disable the account under Admin.
- **Administrator group** — off when empty. Members become administrators here when they sign
  in, and lose it at a sign-in without the group — but only if the group made them one, and
  never the owner or the last administrator. **Anyone who can change that group's membership
  at the provider can make themselves an administrator here**, including through any
  self-service enrollment flow that adds people to groups. Grants and removals are logged.
- **Sign out of the provider too** — signing out of a session the provider started also
  signs out at the provider (and so out of every other application that uses it). Register
  the **Post-logout redirect URI** Settings shows, `<public base URL>/auth/oidc/signed-out`.
- **End sessions here when the provider ends them** — off by default. OpenID Connect
  Back-Channel Logout: when a session ends at the provider, it tells this instance server
  to server, and the sessions that provider session made here are signed out — the same
  person signed in on another device stays signed in. A logout naming only the person signs
  out every session the provider's sign-in made for them. Sessions made by a password, a
  passkey or another service are never touched, nor is anybody else's. Register the **Back-channel logout URI** Settings shows,
  `<public base URL>/auth/oidc/backchannel-logout`, at the provider (in Authentik: the
  provider's **Logout URI**, with **Logout Method** Back-channel), and make sure the
  provider can reach that address. A session ID (`sid`) is not required. Where one is sent,
  a session signed in before this release (which recorded none) is signed out by any logout
  of that person that names a session nothing here holds, but never one recorded under a
  different session. The provider must not encrypt its tokens.
- **Keep checking that people can still use the provider** — off by default. While it is on,
  the app asks the provider about every session its sign-in made: every five minutes or so
  while the session is in use, and hourly when it isn't. Disable somebody at the provider and
  they are signed out here within that time, and can then sign in only through the provider
  until it lets them in again: their password, passkeys and other linked services are
  refused meanwhile. A successful sign-in there lifts that by itself, and an administrator
  can too, under Admin (**Unlock sign-in**). The owner and the last administrator lose
  the refused session but are never held this way.
  - **Set the provider up first**, in this order: allow the **refresh token grant** for this
    application, then its **`offline_access`** scope. In Authentik both are on the provider;
    without the grant, Authentik refuses every check, which the app notices at the first one —
    it logs a warning and leaves that session unchecked. Turning the grant off *later* looks
    the same as everybody being disabled: they are all signed out and must sign in again.
  - Authentik replaces the token at every check by default, so an answer lost on the way ends
    that person's sessions and makes them sign in again. Setting the provider's **refresh
    token threshold** to `days=1` makes it replace one only near its end.
  - Only a refusal of the token itself counts. A provider that is down, slow or answering with
    an error signs nobody out, and is asked again five minutes later.
  - It covers sign-ins made after it was turned on. It can't notice somebody with no session
    from the provider — signed in with a password alone, say — nor somebody removed from a
    group who can still sign in there; disable them under Admin.

An account's link is the provider's own pair of issuer and subject, so changing the Issuer
URL to a different provider leaves existing links unable to sign in — they link again.
The provider's address must be `https://`. For a provider on your own machine during
development only, `OIDC_DEVELOPMENT_HTTP_ISSUER=1` admits `http://` to `localhost` /
loopback, and the app logs a warning at every start while it is set.

**Not supported:** multi-tenant Microsoft Entra ID (the `common` / `organizations`
endpoints). Its ID tokens name each person's own tenant as their issuer, so accepting them
means loosening the exact issuer check that stops one provider's tokens being taken for
another's. A single-tenant Entra app (its own tenant's issuer) works like any other
provider.

**What Authentik sends a back-channel logout for.** Read from Authentik's source and its
"Frontchannel and Backchannel logout" documentation (2025.8 and later): Authentik sends one
whenever one of its own sessions is deleted — a person signing out of Authentik, an
administrator deleting their session, and disabling or deleting the person, since Authentik
deletes a disabled or deleted user's sessions with them. Its logout tokens always carry
`sid` as well as `sub`, so ending one Authentik session signs out only what it made here. A session that simply lapses at Authentik is listed in its
documentation but was not confirmed in the code.

Tested in Chrome/Edge (Chromium), Firefox and WebKit on Windows against a stand-in provider.
Safari and iOS are untested.

### How long people stay signed in

Ten days without opening the app, and thirty days at most however often they do; then they
sign in again. An administrator can end an account's sessions at any time under Admin.

### `trusted_proxy_ips` — required for correct rate limiting

Comma-separated CIDRs whose `X-Forwarded-For` this app believes. The default `127.0.0.1/32`
is **wrong behind Docker**: every user collapses onto the proxy's IP, so login rate limiting
applies to the whole instance at once. Set it to your proxy's address or subnet — the
Settings screen shows the address each request arrives from and warns when forwarded headers
are being ignored. Use the `TRUSTED_PROXY_IPS` environment variable: Hypercorn reads it at
start, and it seeds the Settings value on first run.

```bash
docker run -p 8000:8000 -v trakt-data:/data \
  -e TRUSTED_PROXY_IPS=172.18.0.0/16 \
  ghcr.io/<owner>/trakt-new-shows:latest
```

<details>
<summary>Traefik labels</summary>

```yaml
services:
  trakt-new-shows:
    image: ghcr.io/<owner>/trakt-new-shows:latest
    volumes:
      - trakt-data:/data
    environment:
      # The Docker network Traefik reaches this container on.
      TRUSTED_PROXY_IPS: 172.18.0.0/16
    labels:
      - traefik.enable=true
      - traefik.http.routers.shows.rule=Host(`shows.example.com`)
      - traefik.http.routers.shows.entrypoints=websecure
      - traefik.http.routers.shows.tls.certresolver=letsencrypt
      - traefik.http.services.shows.loadbalancer.server.port=8000
```

Then set `public_base_url` to `https://shows.example.com` in Settings and leave
`cookie_secure` at `always`.
</details>

### `/api/posters/missed` — leave it reachable without signing in

That address is public on purpose: it is reached by the browser following the image
service's redirect, and Firefox sends no session cookie on that hop. It acts only on a
signed, short-lived token the page was drawn with, and refuses any request that isn't an
image loading. If a single-sign-on proxy sits in front of the app, let this one path through,
or failing posters will draw an empty frame instead of the next service's.

### Content-Security-Policy — the app sends its own

Every response carries a strict `Content-Security-Policy` (only the app's own scripts and
styles, pictures only through its image service, YouTube's no-cookie player as the one
embed). **Don't add another one at your proxy**: a browser enforces every policy it
receives, so a second one can block parts of the app. After deploying, check that a page
arrives with exactly one `Content-Security-Policy` header.

### `TRAKT_FAKE_TODAY` — a development-only clock

Set it to an ISO date (`2026-09-01`) and the app believes that is today, so the ███████'s
month rollover can be watched happening. **Never set it on a real instance** — it would
freeze or reopen months against your real data. It is read from the environment only, and
an instance running with it logs a warning naming the date on every boot.

## Configuration

Configuration is done in the **⚙️ Settings** panel and stored in `data/app.db` — credentials
in an encryptable secrets store (see [At-rest encryption](#at-rest-encryption-of-stored-secrets)).

| Setting | What it does |
|---|---|
| **Trakt Client ID / Access Token** | Your Trakt API credentials |
| **Simkl Client ID / Secret** | Optional — see [Simkl](#simkl--an-optional-second-source) for what each feature needs. Each person links their own account |
| **Include Simkl results on the calendar** | Instance-wide, on by default. Untick it and Simkl leaves the calendar at once, cached months included |
| **TMDB API Read Access Token** | Optional — see [TMDB](#tmdb--the-first-describer). The long token, not the short API key |
| **TMDB language / region** | The language TMDB describes titles in (default `en-US`), and the country whose film releases count (default `US`) |
| **Timezone** | Air times are converted to this zone |
| **Default endpoint** | Which calendar to show by default |
| **Pagination limit** | Max items fetched per request |
| **Detail cache (minutes)** | How long cast/episode/video lookups are cached (`0` disables) |
| **Sonarr / Radarr** | Instance URL, API key, quality profile and root folder ("Load profiles & folders" fills the dropdowns) |
| **Seerr** | Instance URL + API key for the request button (Overseerr/Jellyseerr) |
| **Public base URL** | The origin this instance is reached on — see [Serving over HTTPS](#serving-over-https) |
| **Trusted proxy addresses** | Whose `X-Forwarded-For` to believe — see [Serving over HTTPS](#serving-over-https) |
| **Genres / Countries / Certifications / Networks** (Calendar section) | The instance's **content floor** — see below. Not the same thing as your own 🎚️ Filters. |

Two settings are file-only, because a wrong value in the UI could lock the operator out of
the UI that would fix it. Edit `data/settings.json` and restart: `cookie_secure` (see above)
and `allow_open_registration` (default `false`; when `true`, anyone can register without an
invite).

The endpoint, layout and hide-not-watching controls also live in the header. Marking
something "not watching" applies to the **show** — every view, every month, and your share
page — until you turn it back on.

**🎚️ Filters** in the header narrows your calendar by genre, country, language,
certification, network, show type and keyword, and by who lists a title. Filters belong to
your account, so two people reading the same cached month each see it their own way; new
accounts start unfiltered. The button reads **🎚️ Filtered** while anything is held back. The
**📺 TV** and **🎬 Movies** tabs hold separate answers — excluding a genre from your shows
leaves your films alone:

| | 📺 TV | 🎬 Movies |
|---|---|---|
| Services | which services fill your show calendars | which fill your film calendar |
| Genres | ✅ | ✅ (separate answer) |
| Countries — where a title was *made* | ✅ | ✅ (separate answer) |
| Languages — the language it was made in | ✅ | ✅ (separate answer) |
| Networks | ✅ | — (a film has no network) |
| Certifications | US TV Parental Guidelines | MPA film ratings |
| Show types — TMDB's scripted, reality, talk show… | ✅ | — |
| Keywords — TMDB's, typed one at a time | ✅ | ✅ (separate answer) |
| Missing data — no country, language or poster, or two of them | ✅ | ✅ (separate answer) |
| Hide titles only one service lists | ✅ | ✅ (separate answer) |
| Hide shows only TMDB lists that name no network | ✅ | — |
| Release markets and formats — where a film is being *shown* | — | ✅ |

Press a chip once to keep **only** that value, again to **filter it out**, again to clear it.
Anything the chips don't name can be typed in below them. Networks match **exactly** as the
service spells them: `tvN` and `TVN` are two different broadcasters. A keyword is typed one
per box, because some hold a comma (`san francisco, california`); most new titles have no
keywords at all, so filtering one out is the usual use. At least one service has to stay on.

**A title nothing has described yet is shown until it is**, rather than hidden for a fact
nobody has looked up — Simkl's calendar arrives without countries or languages, TMDB's
without networks. Keywords and show types are TMDB's, so they wait for TMDB's own
description, and a title TMDB doesn't list isn't judged by them. The two exceptions are
about who lists a title, which is known at once: **only one service lists it**, and **only
TMDB lists it with no network**, which hides a brand-new TMDB-only listing until TMDB says
where it airs (usually within minutes).

**The switch at the top turns every filter off without clearing any of them** — for "show
me everything for a bit". Your **share links keep filtering** while it is off.

You can also filter from a card: press its genre, country, language, network or
certification and choose *filter out* or *only this*.

> Trakt gates its own calendar filtering behind a [VIP subscription](https://trakt.tv/vip/filtering);
> this app filters the cached response itself, so Filters work on any account.

### The content floor — Settings > Calendar > Genres / Countries / Certifications / Networks

These look like the per-account 🎚️ Filters, but they are **instance-wide** and are applied
before the shared calendar cache is filled: a title excluded here reaches nobody, whatever
their own Filters say. Use it to trim what nobody on the instance watches, or to keep
content off a family instance (Certifications uses the US TV Parental Guidelines and MPA
film ratings). Blank — the default — filters nothing. A change applies at once, months
already cached included, and undoing it brings those titles straight back.

The floor also carries the newer dimensions: **Languages** and **Keywords** (one floor for
TV and films; keywords one per line), **Show types**, **missing data** per medium, **hide
titles only one service lists** per medium, and **hide shows only TMDB lists that name no
network**. Languages is applied before caching like the fields above; the rest judge a whole
card — who lists it, what TMDB says of it — so they apply as each calendar is read, ahead of
every viewer's own filters. A viewer can only narrow further: a switch or missing-data rule
the floor already applies shows in their 🎚️ Filters ticked and fixed.

## TMDB — the first describer

With a TMDB token in Settings, TMDB is the first service asked about any title that
carries a TMDB id — which is nearly every title Trakt or Simkl lists. It describes the
title in the details panel, supplies posters and network logos, and adds its videos to the
panel's menu. Trakt and Simkl answer what TMDB doesn't know, and a season TMDB has no
episodes of goes to the next service that does.
A panel TMDB describes also shows the show's own logo as its heading, the episode airing
next (while it is still to come), finales and mid-season finales in the episode list, and a
season's own trailers ahead of the show's; a film TMDB files in a collection can add the
whole collection to a rankings board from its panel there. A title described before you
upgraded gains these the next time it's re-read, which happens when it is looked at.
Anyone who set their own service order on their **Account** page keeps it; TMDB comes after
the services they named.

**TMDB also lists three calendars**, beside Trakt and Simkl: **Series Premieres** (shows
whose first episode airs that day), **Movie Premieres** (films with a limited, theatrical or
digital release in the instance's TMDB region, on the day of their first release) and
**Season Premieres**. TMDB publishes no season-premieres list, so the app works one out for
each week — the shows on air that week that had nothing on air in the four weeks before,
each checked against TMDB's own season dates. That takes a few hundred requests a week, so
it runs in the background: the first time a week is opened, Trakt's and Simkl's cards show
at once and TMDB's join them within a minute, and the stats box counts the **weeks being
worked out**. TMDB does not fill Season Finales or All Episodes itself, but its episode
lists are what put Simkl's finales on Season Finales (below).

TMDB gives dates, not times. A card TMDB describes — every card, for anyone whose service
order starts with TMDB, which is the default — sits on TMDB's day and shows a time only when
another service's airing falls on that same day. A card shows one value for each detail —
your first service's — and where the services disagree, a small service mark on its poster
opens every service's answer side by side, dates included. TMDB lists far more than the other two (about five times the
series premieres in a typical month, many of them regional or web series): switch TMDB off
for TV or films in 🎚️ Filters, or trim it with **hide titles only one service lists**, **hide
shows only TMDB lists that name no network**, languages, show types or missing data. A
listing arrives without its network, certification, keywords or show type and is looked up
in the background, so for its first few minutes a TMDB-only title is shown even where those
filters would hide it — except by the no-network rule, which hides it until it is.

**Titles are matched across services in the background**, every minute. This month's and
next month's premieres and films that only TMDB lists are looked up on Trakt by their TMDB
id, and where Trakt has the title its own date joins the card; titles Trakt or Simkl list
without a TMDB id are looked up on TMDB, and merge with TMDB's own card where it has one.
Each answer stands for a week. Trakt allows an app 500 reads every five minutes, shared with
the pages you're waiting on, so the lookups spend at most 50 Trakt requests a minute, and
only while the whole app has sent fewer than 350 in the last five minutes — the pages always
keep the other 150. A card costs about three requests, so that's around fifteen cards a
minute, and a month's backlog takes about two hours. Simkl isn't asked in the background, because its lookup needs a person's own account;
opening a card's details asks it then.

**A card shows a button for every service that knows its title.** The services whose
calendars the card is drawn from are in colour; one that knows the title but doesn't list
this airing — or that your calendar leaves out — is greyed until you hover it. The details
panel offers every service that knows the title, wherever it is opened.

**Every search box searches TMDB** when you press Enter, and they behave alike: the
calendar's Find a title and the rankings board's. Twenty results at a time, with **More
from TMDB** for the next twenty. Under the results,
**Also search Trakt**, **Also search Simkl** and **Also search Simkl Anime** appear for each
service *you* have linked; each adds that catalogue's results below the rest, searched with
your own account, and then offers its own **More from …**. (Simkl keeps anime apart from its
TV catalogue, and one search does not reach both.) Typing still lists only titles this
instance already holds, and costs nothing.

**Opening a show gives the same season checklist everywhere**: each season with its episode
count, the suggested one marked, the ones you already have greyed. A rankings board can add
several seasons at once, with the **Whole show** first (dragging a result into a tier adds
the whole title). On the calendar each season is one press: one your calendar already draws
opens its card, any other is added and opens on its card, and one your filters hide says so
where you pressed it. A title found on TMDB is looked up on Trakt and Simkl by its TMDB id
when it's added. A calendar season TMDB found is added as TMDB's own card on a calendar TMDB
lists (a series or season premiere, a film's release); on Finales or All Episodes it opens
the month it should be in.

Get the token at [themoviedb.org → Settings → API](https://www.themoviedb.org/settings/api):
copy the **API Read Access Token** (the long one). The short "API Key" is refused —
it travels in the address of every request, where a credential ends up in logs. Nothing
TMDB answers is kept longer than six months, which is TMDB's own limit; titles on a
rankings board are re-read shortly before then, so they never lose their names.

Without a token, TMDB steps aside and the other services describe titles as before. The
search boxes say TMDB isn't configured rather than searching something else; anyone who
has linked Trakt or Simkl can still add that service to a search.

### Linking your own TMDB account

Once the instance has a TMDB token **and** a [public base URL](#public_base_url--required-for-provider-login-share-links-and-self-healing-posters),
each person can connect their own TMDB account from the **TMDB** row on their **Account**
page: TMDB asks them to approve the app and sends them back. That reaches only what is
theirs on TMDB — their own lists, and their ratings, which a rankings board can then be
seeded from with **★ Seed from TMDB ratings** beside **★ Seed from Trakt ratings** (TMDB
scores in half points; a half rounds up). It changes nothing else: TMDB was already every
search box's catalogue, the calendar's sources stay as they were, and TMDB is never a way
to sign in, so it cannot be anyone's last way in either. **Unlink** on the same row
removes it and tells TMDB to forget the connection; if TMDB can't be reached, the page says
so and the connection can be removed on themoviedb.org under **Settings ▸ Sessions**.

**Approve only a link you started yourself.** TMDB ties an approval to the link, not to
the browser that opened it, so whoever started a link gets the TMDB account of whoever
approves it — approving somebody else's link connects your TMDB account to *their* account
here. TMDB's approval page names this instance's TMDB application.

## Simkl — an optional second source

Simkl fills the calendar alongside Trakt, can sign people in, and can read a linked
account's watch history. **None of it is required**, and each capability is gated
separately:

| What you want | What it needs |
|---|---|
| Simkl titles on the calendar | **Nothing.** The calendar comes from public CDN files that take no id and no token |
| Details for a Simkl-only title (overview, episodes, videos) | **Client ID** — Simkl's per-title endpoints take it as a query parameter |
| **Log in with Simkl** / linking a Simkl account | **Client ID + Secret + Public base URL** |
| Reading a linked account's own Simkl history, searching Simkl's catalogue | Each person's **own** Simkl link |

Create an application at [simkl.com/settings/developer](https://simkl.com/settings/developer),
choosing **"Server apps & services"** — Simkl's OAuth v2 needs its own registration, and a v1
application's credentials will not work. The **redirect URI must match byte for byte**:

```
<your public base URL>/auth/simkl/callback
```

Settings ▸ **Simkl** shows the exact string once a public base URL is saved; copy it from
there, then paste the client id and secret back into the same tab. Each person then links
their own account from their **Account** page, and the link refreshes itself.

### What Simkl's calendar does and does not cover

- It reaches roughly **three years back and three months forward**; outside that, the app
  says the source does not go there rather than drawing an empty month.
- It has **no season-finale listing** of its own. Its Season Finales are the episodes on its
  All Episodes that **TMDB** marks as a finale or a mid-season finale, so they need a TMDB
  token, and a finale appears once TMDB has been asked about its season (done in the
  background, a few minutes' worth after an upgrade). A mid-season finale says so on its
  card.
- Its records arrive without genres, countries, certifications or networks. The app looks
  those up afterwards and shows how many titles are still waiting; until then a title is
  shown rather than filtered out.
- Simkl lists anime films on its anime feed; the app files them onto the movies calendar.

## At-rest encryption of stored secrets

By default, credentials (Trakt tokens, Sonarr/Radarr/Seerr API keys, the TMDB token, and every linked
account's Trakt token) are stored in the database as plaintext. Turning on encryption seals
them with a key that lives **only** in your environment, so a leaked `app.db` (a backup, a
volume snapshot) does not hand over live credentials. It does not defend against full host
compromise — whoever can read the environment has the key too.

### Enabling it

From **⚙️ Settings**, the encryption panel walks through two stages:

1. **Get a key.** Generate one in the UI, or bring your own with:
   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
   **The key is shown once.** Put it in your environment as `ENCRYPTION_KEY` (an `.env`
   file, `docker run -e`, or a compose `environment:` block) and restart.
2. **Verify and encrypt.** After the restart, confirm in Settings that the key survived;
   then one click seals every stored secret and linked token in place.

You can opt out at either step and turn it on later from the same panel.

> **⚠️ Losing `ENCRYPTION_KEY` after enabling makes every sealed secret unrecoverable.** The
> app keeps running and treats them as unset, so credentials must be re-entered and every
> user must re-link Trakt. **Don't re-save credentials while the key is missing** — that
> overwrites ciphertext you could still recover. If a *different* key turns up, an
> administrator is sent to a recovery screen: restore the original key, or run a confirmed
> reset that blanks only the lost values. **Back the key up somewhere durable outside the
> app** — a password manager, not a note beside the database backup.

Non-interactive deployments can set both `ENCRYPTION_KEY` and `ENCRYPT_SECRETS=1`; the app
then seals everything at startup.

### Rotating `ENCRYPTION_KEY`

Rotate the key if you think it may have been seen, or whenever you choose. Nothing is lost
and nobody has to re-link:

1. **Back up the database first.** `app.db` runs in WAL mode, so copying the file out from under
   a running app can miss recent writes or give an inconsistent copy. Use SQLite's online backup,
   which takes a consistent copy while the app keeps running (Docker Compose, with the service
   and volume from above):
   ```bash
   docker compose exec trakt-new-shows python -c "import sqlite3; s = sqlite3.connect('/data/app.db'); d = sqlite3.connect('/data/app-before-rotation.db'); s.backup(d); d.close(); s.close()"
   ```
   Without Docker, run the same `python -c` from the folder holding `data/`, with
   `data/app.db` and `data/app-before-rotation.db`. Or stop the app and copy `app.db` together
   with `app.db-wal` and `app.db-shm`. Either copy is sealed with the old key (below).
2. **Get a new key.** In **⚙️ Settings**, the encryption panel's **Rotate the key…** shows one
   once. Or run the same command as above.
3. **Swap the keys and restart.** Move the current key from `ENCRYPTION_KEY` to
   `ENCRYPTION_KEY_PREVIOUS`, put the new key in `ENCRYPTION_KEY`, and restart. Every stored
   secret opens under either key, new secrets are sealed under the new one, and at start the
   app re-seals everything the old key sealed. The log says how it went:
   `Key rotation: nothing sealed still needs ENCRYPTION_KEY_PREVIOUS; it can be removed …`
4. **Check, then remove the old key.** Once the panel (or the log) says nothing needs
   `ENCRYPTION_KEY_PREVIOUS`, remove it and restart again.

`ENCRYPTION_KEY_PREVIOUS` takes one key or several separated by commas. A key repeated there
(or equal to `ENCRYPTION_KEY`) is ignored, with a warning. Setting it without `ENCRYPTION_KEY`
stops the app at start: that is a new key forgotten halfway, and running would store new
secrets unencrypted.

**If you change `ENCRYPTION_KEY` and forget step 3's other half**, the app sends an
administrator to the recovery screen. Add the old key as `ENCRYPTION_KEY_PREVIOUS` and
restart; nothing has been lost. **Don't** run the reset there — that discards what the old
key could still open.

**A value no configured key opens is left exactly as it is**, and the panel counts it (for
example `app_secrets.value ×1`). It doesn't block the rotation or the removal of the old key.
If the key it was sealed under turns up, add it to `ENCRYPTION_KEY_PREVIOUS` and restart.

**Backups made before the rotation are sealed with the old key.** Keep the old key somewhere
outside the app's environment (a password manager or secrets store) until the oldest of those
backups has aged out. To restore one, start with the current key as `ENCRYPTION_KEY` and the
old one as `ENCRYPTION_KEY_PREVIOUS`; the start re-seals it, and you remove the old key as in
step 4. Take every backup the way step 1 does.

**A new key doesn't replace the credentials it protects.** If the database or a backup was
exposed along with the key, the secrets in it were too: rotate them at each service (the Trakt
and Simkl client secrets, the TMDB token, the Sonarr/Radarr/Seerr API keys) and have users
re-link.

Short-lived signed links the app hands out are made with a key derived from `ENCRYPTION_KEY`,
and those made before the restart stop working. On purpose — honouring them would keep the old
key useful to whoever saw it. Once, right after the restart: an Undo offered before it can't
undo, a "press again to confirm" asks again, and a broken poster shows its placeholder.

### Setting `ENCRYPTION_KEY` for local (non-Docker) runs

`python run.py` loads a `.env` file from the project root before anything reads the
environment:

```bash
cp .env.example .env
# then edit .env and set ENCRYPTION_KEY=<your key>
```

`.env` is gitignored, a real environment variable wins over it, and the Docker image never
reads it.

## Requirements

- Python 3.11+ (3.12 recommended), whose built-in `sqlite3` links SQLite **3.35 or newer** —
  true of the Docker image and of any current Python build; only an old distribution's system
  Python (Ubuntu 20.04 ships 3.31) falls short
- A free [Trakt API](https://trakt.tv/oauth/applications) application (Client ID + Access Token)
- Optionally, a [Simkl](https://simkl.com/settings/developer) application — see
  [Simkl](#simkl--an-optional-second-source) for which parts need one and which need nothing

## Project layout

A shared kernel flat at the root of `app/`, plus one package per feature. Which
package may import which is not a convention but a test —
`tests/kernel/test_layering.py` declares every permitted edge with its reason and
fails on an undeclared one.

```
app/
  main.py           App construction, lifespan/heartbeat, error pages. The
                     composition root: it registers every feature's router
  ── the kernel: no feature, so every feature may depend on it ──
  config.py         Settings model + persistence (secrets/globals in data/app.db, two
                     recovery fields in data/settings.json)
  db.py             SQLite connection policy + schema migrations (data/app.db)
  cache.py          TTL blob cache for detail lookups (shares api_cache)
  secrets_box.py    At-rest encryption primitive (seal/open under ENCRYPTION_KEY, and
                     ENCRYPTION_KEY_PREVIOUS during a rotation)
  http_pool.py      One pooled httpx client per outbound service
  chrome.py         The page context every route merges in (nav flags, version)
  assets.py         The cache-busted asset registry each page's <head> renders from
  templating.py     The one Jinja environment
  route_params.py   The query coercions the route modules share
  endpoints.py      Calendar endpoint registry
  changelog.py      CHANGELOG.md, parsed once, for the in-app modal
  perftrace.py      Where a request's time went
  timezones.py      Curated IANA timezone list
  csp.py            The Content-Security-Policy, and the hashes of the two inline blocks
  details_panel.py  The one details panel every surface draws
  youtube.py        Which YouTube video a service's value names, if any
  logging_setup.py  Console logging, plus the optional LOG_FILE
  files.py          Writing a file another thread may be reading: whole, or not at all
  ── at the root without being kernel ──
  authz.py          Route authorization: declare-or-denied, CSRF/origin rules,
                     the shared JSON body guard. Auth tier, not kernel
  settings_routes.py   Settings and the Trakt device-authorization flow
  ── auth: a layer every feature may depend on, not a peer feature ──
  auth/             passwords, sessions, cookies, identities, handshakes, invites,
                     lockout, prefs, users, levels, admin
    routes.py         Onboarding, register, sign in/out (passkeys too), account page
    passkeys.py       Passkeys: the relying party, options, verification and storage
    admin_routes.py   Admin screen: accounts, invites, retired identifiers
    provider_login.py The sign-in/register/link completion every provider shares
    provider_avatars.py  Seeding an account's picture from the service it signed in with
    trakt.py          The Trakt OAuth flows and refresh-token renewal
    trakt_routes.py   "Log in with Trakt" (OAuth redirect flow)
    simkl.py          The Simkl OAuth v2 flow, with PKCE, refresh and revoke
    simkl_routes.py   "Log in with Simkl"
    plex.py           The Plex PIN flow
    plex_routes.py    "Log in with Plex" (PIN flow)
    encryption_flow.py   Enable/verify/encrypt lifecycle, key-health canary, recovery
    encryption_routes.py Admin encryption endpoints + the recovery screen
    secrets_backfill.py  Seal-in-place conversion shared by the enable flow and Settings
    sealed_stores.py     The one list of columns holding sealed values
    key_rotation.py      Re-sealing under a new ENCRYPTION_KEY at start, and its status
  ── the features ──
  calendar/
    routes.py         The calendar, the month picker, and the tile/detail endpoints
    cache.py          Global UTC window cache + the read path over it
    resolve.py        Which source answers each field of a card two services describe
    enrich.py         Filling in what a source does not publish (genres, network, …)
    filter.py         The read-time genre/country/certification/network filter
    state.py          Per-user not-watching marks (all views) + change detection
    share_routes.py   Public read-only calendars (/s/, /u/, /c/)
    share_links.py    Share-link settings + URL building
    share_code.py     The compact ?p= code a share link is handed out as
    share_card.py     The 1200x630 picture a share link unfurls into
    share_card_cache.py  Rendered cards on disk (data/share_cards), keyed by content
    share_highlights.py  The premieres a month's share picture is chosen to feature
  metadata/         The title store every feature reads: what each service says
                     about a title, which title a set of ids is, and the one way in
    __init__.py       ensure / store_records — registering a title, and the one
                       place the app asks a service for its id by shared id
    identity.py       A title's key, its aliases, and how a key moves up
    holders.py        Every column holding a title's key, moved together on a re-key
    rows.py           Each service's rows for a title and its episodes, and how
                       long each may be kept
    descriptions.py   A service's description of a title, filed and read back
    panel.py          The details panel's answer, from the store first
    labels.py         What a ███████ or board row is called and counts, read with it
    refresh.py        Re-reading what a page found stale, behind the page
    pictures.py       A picture that won't load: the next one, and the title healed
    picture_routes.py The public address such a picture reports to
    typed_search.py   The stored titles an add box lists as you type
    backfill.py       Registering, once, everything stored before the store existed,
                       and the words the ███████'s and boards' rows carried
  ████████/         The █████ ███████: store, live counts, month rollover, backup,
                     per-user prefs, and the calendar premiere import
    routes.py         The ███████ page and its API
    backfill.py       Filling in never-███████ months from █████ ███████
    █████_███████.py  The incremental per-user █████ cache the ███████ reads
    ███████_settings.py  The settings dialog's lists, and what its controls save
    ███████_fmt.py    Which bucket a show is in, and the two ███████ posts
    prune.py          A hand-run pass over stored months (python -m)
  ranker/
    core.py           The board data layer: tiers, entries, ordering, and what a
                       board keeps of the titles and tiers taken off it
    routes.py         The rankings page and its board API
    item_keys.py      What a board row is called: a title, or one season of it
    seasons.py        What a season row is called
    sources.py        Where rankable titles come from
    imports.py        Seeding a board from what the viewer has finished
    exports.py        Turning a board into the thing a user takes away
    grid_builder.py   The exported poster grid: pixels, and nothing else
  media/
    posters.py        Which picture a title has, and the tiles on disk that the
                       share card and a board export composite
    logos.py          Which logo a network has (a table; badges draw it through the
                       image proxy), and the one tile a download composites
    artwork.py        Poster URL bookkeeping (show_posters, season_posters, a
                       title known to have none); no downloads
    user_images.py    Per-user avatar and grid-header images
    imaging.py        Font, text-in-a-box and circular-mask primitives
  integrations/     The three services a user points at their OWN server
    routes.py         Sonarr / Radarr / Seerr: status, options, add-to-library
    arr.py            Sonarr / Radarr
    seer.py           Overseerr / Jellyseerr
  sources/          Per-account source preferences; no routes of its own
    prefs.py          The stored preference and the vocabulary it is written in
  providers/        The calendar-source seam: the Record, capabilities, the registry
    base.py           What a source produces and what every source must implement
    detail_source.py  Which service a details panel asks about a given title
    title_search.py   The one title search the calendar, boards and add dialogs share
    videos.py         Every service's videos for a title, pooled into one ordered list
    tmdb/             transport, normalize, detail, search (posters and logos fetch through it)
    trakt/            transport, calendar, detail, sync, releases, watchlist
    simkl/            transport, calendar, detail, sync, titles, watchlist
  templates/        Jinja2 templates
  static/           CSS (one bundled stylesheet), JS (one directory per page), images
run.py              Dev runner (Hypercorn)
tests/              Mirrors app/ — kernel, providers, calendar, metadata, ████████,
                     ranker, auth, media, integrations — plus encryption/, which is named
                     for a concern because the at-rest key path spans two packages
```

## License

Released under the [MIT License](LICENSE).
