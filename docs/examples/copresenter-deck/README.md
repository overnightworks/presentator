Audience: a deck author who wants the co-presenter in their deck.

The overlay is the Slidev addon `slidev-addon-presentator`, which Presentator's
toolchain carries. Enable it with one line in the deck's headmatter:

```yaml
addons:
  - slidev-addon-presentator
```

Copy nothing. The deck builds where a toolchain carries the addon, which is a
Presentator instance; a local `slidev` needs the addon installed beside it.

A deck that used to copy `custom-nav-controls.vue`, `style.css`,
`components/CoPresenter.vue` or `public/pcm-capture-processor.js` removes those
copies in the same commit that adds the line. Slidev composes these files from
every root, so a kept copy mounts the overlay twice: two AI switches, two
microphones and two speakers.

The presenter toolbar uses the signed-in Presentator origin's relative
`/copresenter` routes. It names the deck it is shown from (the slug in the
deck's address) when it asks whether hearing is ready and when it opens the
talk; Presentator answers only for a built deck the person owns. Presentator
checks the existing session before readiness or the talk, and the talk stays open
only while the AI is on. The instance speaks and hears through the shared
speech service, a service inside the cluster the instance runs in.

The folder contract is [decks](../../decks.md).
