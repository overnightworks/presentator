# People

Audience: whoever calls or operates the people route, above all the admin who calls it with their own
access token. The contract (the body, the token rules, the order the caller follows) is owned by
platform's [`docs/people.md`](https://github.com/overnightworks/platform/blob/main/docs/people.md);
this page states only what Presentator does with it. Each rule carries the ID
that a test cites.

## Erase a person

`DELETE /api/admin/people/{subject}` erases the person whose Keycloak subject
is `{subject}`. `?dry_run=true` counts and changes nothing.

- PE-1: Erasure takes every row of the person: their account, sessions,
  preferences and key draft, and every source they own with its decks, runs,
  mirror and builds. It takes only the named person's rows.

More on PE-1: A session ends with its account row by the database's cascade.

- PE-2: The counts of a real run are what was removed. A dry run changes
  nothing and answers the real run's counts with `dry_run` true. Both answer
  the `people_erasure` v1 body with `kinds`, counted by
  [kind](../src/presentator/contracts/people.py); `affects_others` is always
  empty.

| ID | Answer | When |
| --- | --- | --- |
| PE-3 | 200 | Erased, previewed, or the subject is unknown (zero counts, no row made). A repeat answers zero. |
| PE-4 | 401 | No token, or any verification failure. |
| PE-5 | 403 | A valid token without the admin group or a group below it. |
| PE-6 | 409 | A refresh or build in this process holds the lock for longer than 60 seconds; nothing was deleted. `Retry-After` is the wait in whole seconds, and `busy` lists the running work. |
| PE-7 | 422 | `dry_run` is not a boolean; nothing was deleted. |
| PE-8 | 500 | A mirror or build directory could not be removed, or the object store did not delete a run; the body is the 200's plus `leftover` (below). |

More on PE-6: A refresh in another process is waited for up to the build timeout
(300 seconds by default) and then answers 500 (PE-15). The caller's timeout must exceed
60 seconds plus the build timeout.

More on PE-8: The person remains and a repeat finishes it. A plain 500 without
`leftover` is a failed step (below).

- PE-9: Every answer carries `Cache-Control: no-store`.
- PE-10: A request never creates an account.

### What is left

- PE-11: A real run tries every source the person owns, even after one could
  not be removed. A source whose mirror or build directory stays keeps its rows
  and the person keeps the account; every other source is still removed.
- PE-12: The leftover 500 carries `dry_run` `false`, `kinds`,
  `affects_others` `[]` and `leftover`. `kinds` holds what this attempt
  removed: the account and a source that stayed count zero. The `mirrors`
  count counts source rows, not mirror directories on disk.
- PE-13: `leftover` names only directories, one entry per directory that stayed:
  `{kind, count, path}` with `count` 1. `kind` is `mirrors` or `builds`.

More on PE-13: A run the store did not delete is no directory: it is not listed,
and `leftover` may then be empty.

- PE-14: `path` is relative to the data volume, as `mirrors/<64 hex digits>.git`
  or `builds/<run>`, the first part being the configured directory's own name. A
  path never holds a source name, an address, a deck, a commit, an email or file
  content.

More on PE-14: A mirror's hex name is the SHA-256 of the source address, so it
can be checked against a guessed address.

- PE-15: A stored build that lies where no run can be placed (a corrupted row or
  a changed builds root) has no directory to name: the run still tries every
  other source, keeps the account, and fails with a plain 500.

More on PE-15: No `person erase:` line is written for that call; the server logs
the exception with the source's internal id. A source's removal that waits out
the build timeout for another process's refresh fails with a plain 500 when that
wait ends, and a repeat resumes the erasure.

- PE-16: The `person_erasure.ended` line of a leftover holds the kinds and
  counts left over and removed, never a path or a name; the mirror's own warning
  names the source's internal id.

More on PE-16: Its reason is `store_unavailable` when the store kept a run, else
`disk_leftover`.

- PE-17: A dry run never lists a leftover.

## Export a person

`GET /api/admin/people/{subject}/export` answers a ZIP.

- PE-18: The ZIP is `application/zip` holding the `people_export` v1 body, its
  file name names no subject, and its root holds `export.json` and nothing
  else. The body holds `app`, `subject`, `exported_at` (UTC, `Z`, whole
  seconds), `data`, `files` and `withheld`.
- PE-19: `data` holds every row keyed by the person (account, sessions,
  preferences, key draft, sources with their decks and runs) and only those, as
  the [export records](../src/presentator/contracts/people.py) show them.
- PE-20: `files` is always empty, because builds and mirrors derive from git.
- PE-21: The secrets are never read into the export. `withheld` counts each
  kind left out under its own word: `source-credential`, `hook-secret-hash`,
  `key-draft-private-key`, `refresh-token` and `id-token`, each with `reason`
  `secret`.
- PE-22: The ID token is a session secret: it is exported under `withheld`
  with `reason` `secret`, and a session without one adds no entry.
- PE-23: An unknown subject, and a person who owns no row, answers 200 with
  `data` exactly `{}`, `files` `[]` and `withheld` `[]`; no account is made. The
  answers 401 and 403 are the erase route's, and every answer carries
  `Cache-Control: no-store`.
- PE-24: The `person_export.ended` line holds the withheld counts and names nobody.
- PE-31: Each exported session carries the account language stored at its
  sign-in, `null` where the account named none; the language is not withheld.

A source address is exported as stored: its authority carries no credential
part; a secret typed into a path or query is exported as typed.

## Who may call

- PE-25: Only an access token of the instance's Keycloak client, with that
  client as its one audience, type `at+jwt`, an `azp` listed in
  `PRESENTATOR_TOKEN_CLIENTS` and the admin group or a subgroup. `webauth`
  checks it.

More on PE-25: `/api/admin/` takes an access token alone, never the cookie.

- PE-26: On the rest of `/api/` a person's access token is the account
  behind it, admitted as a sign-in admits, with no session.

More on PE-26: A token beside a cookie decides, and an invalid one is refused
without falling back to the cookie.

- PE-27: Sign-out, back-channel logout and a Keycloak block do not end a
  token before `exp` plus leeway.
- PE-28: The people route and the admission of a token client's token exist
  only while `PRESENTATOR_TOKEN_CLIENTS` names a client; with the setting empty
  (the default) neither exists. The agents MCP token is another audience and
  never reaches the people route.

## What is logged

- PE-29: One line per call: the operation, the outcome and the counts. It
  names neither the caller nor the person.
- PE-30: No log line holds a request path: the request line names the route
  template.

## Known gap: builds and mirrors that outlive an erasure

By the time the erasure answers, the rows and the store objects of every run
its decks deliver from are gone. A copy of such a run on another process's disk
goes at that process's next source poll tick ([decks](decks.md), DK-20), so it
outlives the erasure by up to `PRESENTATOR_SOURCE_POLL_SECONDS`, 300 s by
default ([configuration](configuration.md)). PE-8 and PE-11 to PE-14 speak of the
disk of the process that runs the erasure: a mirror of an erased source on
another process's disk is no leftover, holds no row or account back, and goes
at that process's next source poll tick ([sources](sources.md), SR-13), so it
outlives the erasure by up to that time too. Superseded builds and leftovers in
the store go at the end of the next refresh pass of the process holding the
refresh (DK-14), or later while that pass refuses.
