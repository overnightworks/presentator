# Runbook: configure Keycloak for sign-in

Symptom: an instance has no Keycloak client yet, or sign-in is wrong: every
person lands on "No access", a logout ends on a Keycloak error page, a
sign-out in Keycloak leaves the presentator session standing, or a person's
agent is refused at `/mcp`. Impact: people or their agents cannot sign in, or a
session outlives its sign-out until its 12 h cap.

Reader: the administrator of the Keycloak realm. There is no password login and
no `/setup`: [sign-in](../sign-in.md) (SI-2). The platform's realm is declared
in `infrastructure/keycloak/realm.yaml` of overnightworks/platform, client
`presentator`: its values live there and change there. The steps say what any
realm, one of your own included, must hold for presentator.

## Check

1. `curl -s <issuer>/.well-known/openid-configuration` answers a document whose
   `issuer` is exactly `PRESENTATOR_OIDC_ISSUER`.
2. Sign in: a member of `REALM_LOGIN_GROUP` lands on the lobby, a non-member
   sees "No access". Log out: the browser returns to `/login`. An INFO log line
   records an account's creation or role change (event kind, Keycloak subject
   id, role).
3. Sign in, end that session in Keycloak, then reload the lobby: it goes to
   Keycloak's sign-in instead of showing the lobby (SI-10).
4. Where agents are used, ask the agent of a member of `REALM_MCP_GROUP` who
   has signed in to list their decks: it answers with that person's decks.

## Fix

The instance's `PRESENTATOR_PUBLIC_ORIGIN` and `PRESENTATOR_TALK_ORIGIN` (both
https) are known. The names starting `REALM_` are
[settings](../configuration.md) the deployment hands the instance.

1. Create a confidential client whose id is `REALM_CLIENT_ID`, with the
   standard flow and service accounts on: the instance asks for a token of its
   own to call the speech service. Write its secret to a file whose absolute
   path is `PRESENTATOR_OIDC_CLIENT_SECRET_FILE`. The file is read once at
   start, minus one trailing newline. Rollback: delete the client and the file.
2. Set `PRESENTATOR_OIDC_ISSUER` exactly to the `issuer` of the realm's
   discovery document, without a trailing slash. The token's `iss` is compared
   with it character for character: nothing is normalised and an explicit port
   stays part of it. Rollback: restore the former value and restart.
3. Give the client the scopes `profile` and `groups`, and the scope
   `REALM_SPEECH_SCOPE` at least as an optional one: the sign-in asks for them.
   Turn `full.path` on in the groups mapper. With bare group names nobody
   matches `REALM_LOGIN_GROUP` and every sign-in shows "No access". Members of
   `REALM_LOGIN_GROUP` are admitted; members of `REALM_ADMIN_GROUP`, a group
   strictly below it, are admins. Rollback: undo the scope and mapper changes.
4. Register the client's back-channel logout URL. It is the instance's
   `/auth/backchannel-logout` at an address Keycloak reaches directly; the
   platform's realm holds `http://web.presentator.svc:8000/auth/backchannel-logout`,
   the web Service in plain HTTP. The route answers a `POST` under any Host but
   the talk host's, and the signed Logout Token is its only control, so whoever
   deploys keeps the path off the public internet. On the platform, Traefik
   refuses the path on every host, and the namespace's NetworkPolicies admit
   only Traefik's and Keycloak's pods to the web's port. A valid Logout Token
   ends every session of its subject, on every device; without the URL, a block
   in Keycloak ends a session only at its 12 h cap. Rollback: remove the URL.
5. Register `<PRESENTATOR_PUBLIC_ORIGIN>/login` as the post-logout redirect
   URI, or Keycloak shows an error page at every logout. Rollback: remove it.
6. Register both `<PRESENTATOR_PUBLIC_ORIGIN>/auth/callback` and
   `<PRESENTATOR_TALK_ORIGIN>/auth/callback` as valid redirect URIs: the talk
   host signs in at its own. Rollback: remove them.
7. Re-run the Check.

### Let an agent act as a person

For the symptom that a person's agent is refused at `/mcp` (Check step 4).

The lobby always serves `/mcp` and its discovery document, and the platform's
route to the lobby host takes them to the internet. A person's agent reaches the
person's account through `<PRESENTATOR_PUBLIC_ORIGIN>/mcp`, as that person: it
lists their decks, sees whether each is built and why a build failed, reads
their text, reads who is signed in and the account's theme, and sets that
theme. It never deletes, shares, publishes or sends anything out, and never
acts as an admin: the settings, the sources and the people routes stay closed
to its token. Each route's tool or exclusion is declared beside the route. The
realm names below are the values of the `REALM_` keys the deployment hands
(see [configuration](../configuration.md)).

1. Use the shared agents client (`REALM_MCP_CLIENT_ID`): one public client for
   every app, with client authentication off (no secret) and PKCE S256; it is
   no entry of `PRESENTATOR_TOKEN_CLIENTS`.
2. Create one optional client scope for this app, named `REALM_MCP_SCOPE`.
   Give it an audience mapper whose included custom audience is
   `<PRESENTATOR_PUBLIC_ORIGIN>/mcp`, so a token requested with this scope has
   that as its only audience. Put no audience on the client itself: the other
   apps' fronts use the same client.
3. Assign the scope to that client as an optional scope.
4. Create the group `REALM_MCP_GROUP` for the people whose agents may
   call. A token needs this group
   besides the app's own.
5. Keep the realm's agent group `REALM_AGENT_GROUP`. A service account in it, with the
   app's groups and scope on its token, signs in at `/mcp` with its own client
   as an agent; the app creates its account on that first call. It sees no
   deck: decks belong to people. Its token carries the `agent_owner` and
   `agent_name` claims, which the realm must set on it.
6. Leave the realm's access token lifetime at 300 seconds: the app adds none.

For a person's agent, the person must have signed in once in a browser: a token
of a person's subject the app has no account for is refused, and no account is
made from it.

Rollback: remove the scope, its assignment to the shared client and the
`REALM_MCP_GROUP` group. After the steps, re-run the Check.

## Escalate

The platform's realm and its network rules belong to the platform owner. A
sign-in that still fails with a client that holds all of the above goes to the
webauth owner, and an agent still refused at `/mcp` goes to the agents owner.
