# Decks

Audience: whoever writes a deck for this instance, or changes or operates the
decks surface. This page holds the deck author's folder contract and the decks
surface's ruled sentences, each with the ID its test cites. How a deck is
listed, built and delivered is in the code; the reasons for the sandbox and the
talk host's own origin are in [constraints and reasons](ARCHITECTURE.md#6-constraints-and-reasons).

## The deck folder

Ruled by the operator.

Authors outside this repository rely on these rules. Local assets,
`fonts.provider` and `favicon` are the steps of the runbook
[prepare a deck for the build](runbooks/prepare-a-deck-for-the-build.md).

- DK-1: A folder is a deck when it carries `slides.md` and a `deck.toml` that
  names a `title`.
- DK-2: The folder name is the deck's address, so a title change moves no
  link.
- DK-3: `language` is optional. A language tag the lobby's catalogs offer is the
  language the co-presenter hears first and the language of the room's words,
  and any other value, or none, reads as the catalogs' source language.

More on DK-3: It hears the other offered languages as well.

- DK-4: The build has no network and writes nothing outside the deck, so a
  deck builds only with the themes and addons `packages/slidev/package.json` carries and
  with the files it carries itself.
- DK-5: The co-presenter is the one headmatter line
  `addons: [slidev-addon-presentator]`, and a deck copies none of its files.

## Who sees a deck

Ruled by the operator.

- DK-6: Only the account that owns a deck's source sees the deck in the list
  and opens its deck page, projector, presenter and PDF. No other admin does
  either.
- DK-7: A foreign deck answers like a deck that does not exist: the same status,
  body, relevant headers and redirects. The response time is not promised.

More on DK-7: Two answers show other decks on purpose: the count of decks that a
source's removal names, and DK-12.

- DK-8: An admin without decks sees an empty list, and its hint names no other
  admin's Git address.
- DK-9: A member without the admin role owns only the sources an admin
  created for them, by naming their username on Add source, and sees only
  those decks.
- DK-10: A deck always belongs to the owner of its source and never changes
  hands. Removing the source removes its decks for everyone, and a new owner
  arises only by creating the same address again.
- DK-11: Whoever falls out of the admin group keeps their decks and still sees
  and opens them: list, deck page, talk and PDF.
- DK-12: When two sources carry the same folder, the source that had it first
  keeps it, and the second source's deck appears for nobody, its owner
  included.
- DK-13: A talk runs on its own host, so deck code cannot reach the lobby: a
  session of one host is no session at the other. The host name stays in
  configuration.

## The talk's windows

Decided by the head.

- DK-21: A projector or presenter window opened while another window of the
  same talk is open joins it, DK-23 aside: it shows that window's slide and
  clicks and moves none by appearing.
- DK-22: Where the open windows stand apart, a joining window takes the
  presenter window's position.
- DK-23: A presenter window opened at the address of a slide after the first
  does not join: it leads the other windows there.

More on DK-21: With no other window open, a window starts at its address. A
window that reloads keeps its own position.

## How long a deck and its build stay

Ruled by the operator.

- DK-14: The active build and PDF stay. A superseded build goes at the next
  delivery of its deck, and no build without an active deck stays in the store
  or on disk.
- DK-15: A deck whose folder is missing is deleted 30 days after the first
  refresh that missed it. Only a refresh that could read the source and still
  misses the folder deletes it.

More on DK-15: A folder still in the repository counts as there, even without a
readable `deck.toml` or `slides.md`. An unreadable source deletes nothing, while
an emptied branch or another repository behind the same source counts as read.

- DK-16: After the 30 days, the deck's row, build and PDF go. The source's
  mirror keeps the folder in its git history until the source is removed.

More on DK-16: A folder pushed again is a new deck at the same address, built at
once. A renamed folder is a new deck at once, and its old address stops
answering and goes after 30 days.

- DK-17: Until it is deleted, a marked deck holds its address against every
  other source.

More on DK-17: After that, another source with the same folder name takes the
address at its next refresh at the latest, even another person's source, and old
links then show its deck.

- DK-18: A source's decks are the folders directly under its folder, or
  directly under the repository's top when it names none. The folder's own name
  stays the deck's address.
- DK-19: A build a refresh finds still running was left by a process that ended:
  the refresh calls it interrupted and builds that commit again without a new
  push.

More on DK-19: A commit that another toolchain built or tried is not built again
while a process of that toolchain runs, so a rollout and a rollback never
rebuild each other's decks; once none runs, the commit builds under the
toolchain that remains.

- DK-20: Every process serves every build, its talk, its PDF and the deck's text
  the co-presenter reads, from the store the build was kept in, through a copy
  on its own disk.

More on DK-20: A process keeps serving a copy it holds while the store does not
answer; without a copy, the talk and the PDF answer 503, unavailable rather than
missing. A copy of a build no deck names any more, after a new delivery, a
removal or an erasure through another process, goes at that process's next
source poll tick. A deck whose build was written before builds were kept in the
store, or by a release that keeps none there, has no talk until the next refresh
builds it again.
