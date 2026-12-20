import asyncio

from pepo.contracts.frames import (
    FRAME_DATA,
    FRAME_RESIZE,
    FrameDecoder,
    encode,
    encode_resize,
    read_frame,
    resize_payload,
)


def test_decoder_handles_split_frames():
    data = encode(FRAME_DATA, "안녕".encode()) + encode_resize(80, 24)
    d = FrameDecoder()
    got = []
    for i in range(len(data)):
        got += d.feed(data[i : i + 1])
    assert got[0] == (FRAME_DATA, "안녕".encode())
    assert got[1][0] == FRAME_RESIZE and resize_payload(got[1][1]) == (80, 24)


async def test_read_frame_eof():
    r = asyncio.StreamReader()
    r.feed_data(encode(FRAME_DATA, b"x"))
    r.feed_eof()
    assert await read_frame(r) == (FRAME_DATA, b"x")
    assert await read_frame(r) is None
