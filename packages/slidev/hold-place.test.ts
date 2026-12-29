import { describe, expect, it } from 'vitest'

import { holdPlaceMs } from './copresenter/hold-place'

describe('where a pause holds the sound that plays', () => {
  it.each([
    ['at the first word end after the place', 200, [400, 800], null, 400],
    ['at the word end after the one it stands on', 400, [400, 800], null, 800],
    ['at once without word marks', 200, [], null, 0],
    ['at once when no stop is left', 900, [400, 800], null, 0],
    ['at the word end before the play-out place', 500, [800], 600, 800],
    ['nowhere at the play-out place, so it plays out', 600, [800], 600, null],
    ['nowhere past the play-out place', 700, [800], 600, null],
  ] as const)('holds %s', (_situation, playedMs, stopsMs, playsOutFromMs, place) => {
    expect(holdPlaceMs(playedMs, stopsMs, playsOutFromMs)).toBe(place)
  })
})
