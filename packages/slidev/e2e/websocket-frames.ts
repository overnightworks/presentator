// The raw RFC 6455 frames the fake servers write and read.

export function closeFrame(code: number) {
  return Buffer.from([0x88, 0x02, code >> 8, code & 0xff])
}

export const Opcode = { TEXT: 0x01, CLOSE: 0x08 } as const

// The client's whole masked frames at the head of `data`, unmasked, and the
// bytes of a frame that has not arrived whole.
export function takeClientFrames(data: Buffer) {
  const frames: { opcode: number, payload: Buffer }[] = []
  let offset = 0
  while (offset + 2 <= data.length) {
    const short = data.readUInt8(offset + 1) & 0x7f
    const lengthBytes = short === 126 ? 2 : short === 127 ? 8 : 0
    const maskAt = offset + 2 + lengthBytes
    if (maskAt > data.length) break
    const length = short === 126
      ? data.readUInt16BE(offset + 2)
      : short === 127 ? Number(data.readBigUInt64BE(offset + 2)) : short
    const end = maskAt + 4 + length
    if (end > data.length) break
    const payload = Buffer.from(data.subarray(maskAt + 4, end))
    for (const index of payload.keys()) payload[index]! ^= data[maskAt + (index % 4)]!
    frames.push({ opcode: data.readUInt8(offset) & 0x0f, payload })
    offset = end
  }
  return { frames, rest: data.subarray(offset) }
}

// One unmasked text frame; RFC 6455 marks a payload of 126 bytes or more with 126
// and a 16-bit length.
export function frame(message: string) {
  const data = Buffer.from(message)
  const header = data.length < 126
    ? Buffer.from([0x81, data.length])
    : Buffer.from([0x81, 126, data.length >> 8, data.length & 0xff])
  return Buffer.concat([header, data])
}
