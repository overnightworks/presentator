// Where a pause holds a sound that has played `playedMs`: at the first word end
// after that place, at once (0) when there is none, and nowhere (null) once it
// plays out.
export function holdPlaceMs(playedMs: number, stopsMs: readonly number[], playsOutFromMs: number | null): number | null {
  if (playsOutFromMs !== null && playedMs >= playsOutFromMs) return null
  return stopsMs.find((stop) => stop > playedMs) ?? 0
}
