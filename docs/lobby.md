# Lobby

Ruled by the operator.

Audience: whoever changes or operates the lobby's header, theme and language.
This page holds the lobby's ruled sentences, each with the ID its test or check
cites. The legal links are [sign-in](sign-in.md) SI-13, which owns them for both
pages. The catalog rule stands in [the architecture overview](ARCHITECTURE.md#5-crosscutting-concepts)
under "Words and look".

- LB-1: The instance has no language of its own; the admin sets its name only.

More on LB-1: A signed-in person whose account names a language presentator has
a catalog for sees that language; everyone else sees the browser's language
where presentator has a catalog for it, and German where the browser names none.
The sign-in pages and the sign-in redirect follow the same order.

- LB-2: The lobby has no account page. Each person chooses the theme in the
  person menu, the instance sets no theme, and whoever chooses none gets Follow
  system.
- LB-3: A theme change reaches the whole lobby at once, without a reload.
- LB-4: "Not found" and "for admins" show inside the lobby.
- LB-5: Browser storage holds only SvelteKit's navigation state in
  `sessionStorage`. The lobby keeps no app data, form input or secret there and
  uses no `localStorage`.
- LB-6: The content security policy admits exactly one inline style,
  SvelteKit's announcer style, by the sha256 webauth's page shell takes from
  the build, with `'unsafe-hashes'`.
