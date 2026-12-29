"""The QR code for pairing, as SVG.

A HomeKit setup URI has exactly 20 characters from the QR alphanumeric set,
which is what the smallest symbol (version 1, error correction M) can hold.
So this supports only that one symbol.
"""

from __future__ import annotations

SIZE = 21
_DATA_WORDS = 16
_CHECK_WORDS = 10
_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"
# Format bits for error correction M with mask 0, including their own check bits.
_FORMAT = 0b101010000010010


def _multiply(a: int, b: int) -> int:
    """Multiply in GF(256) with the polynomial that QR codes use."""
    result = 0
    while b:
        if b & 1:
            result ^= a
        a = (a << 1) ^ (0x11D if a & 0x80 else 0)
        b >>= 1
    return result


def _check_words(data: list[int]) -> list[int]:
    generator = [1]
    root = 1
    for _ in range(_CHECK_WORDS):
        shifted = [*generator, 0]
        for i, value in enumerate(generator):
            shifted[i + 1] ^= _multiply(value, root)
        generator = shifted
        root = _multiply(root, 2)
    rest = [*data, *([0] * _CHECK_WORDS)]
    for i in range(len(data)):
        factor = rest[i]
        for j, value in enumerate(generator):
            rest[i + j] ^= _multiply(value, factor)
    return rest[len(data) :]


def _bits(text: str) -> str:
    if len(text) > 20 or any(c not in _ALPHABET for c in text):
        raise ValueError("The text does not fit this QR code")
    values = [_ALPHABET.index(c) for c in text]
    bits = f"{0b0010:04b}{len(text):09b}"
    for i in range(0, len(values) - 1, 2):
        bits += f"{values[i] * 45 + values[i + 1]:011b}"
    if len(values) % 2:
        bits += f"{values[-1]:06b}"
    bits += "0" * min(4, _DATA_WORDS * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    words = [int(bits[i : i + 8], 2) for i in range(0, len(bits), 8)]
    words += [0xEC, 0x11] * _DATA_WORDS
    words = words[:_DATA_WORDS]
    return "".join(f"{w:08b}" for w in words + _check_words(words))


def matrix(text: str) -> list[list[bool]]:
    """Return the modules of the QR code, dark ones as True."""
    grid: list[list[bool | None]] = [[None] * SIZE for _ in range(SIZE)]

    for top, left in ((0, 0), (0, SIZE - 7), (SIZE - 7, 0)):
        for row in range(-1, 8):
            for column in range(-1, 8):
                y, x = top + row, left + column
                if 0 <= y < SIZE and 0 <= x < SIZE:
                    ring = max(abs(row - 3), abs(column - 3))
                    grid[y][x] = ring in (0, 1, 3)
    for i in range(8, SIZE - 8):
        grid[6][i] = grid[i][6] = i % 2 == 0
    grid[SIZE - 8][8] = True

    fmt = [bool(_FORMAT >> (14 - i) & 1) for i in range(15)]
    around = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8)]
    around += [(7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
    split = [(SIZE - 1 - i, 8) for i in range(7)] + [(8, SIZE - 8 + i) for i in range(8)]
    for bit, first, second in zip(fmt, around, split, strict=True):
        grid[first[0]][first[1]] = bit
        grid[second[0]][second[1]] = bit

    bits = iter(_bits(text))
    upwards = True
    for right in (20, 18, 16, 14, 12, 10, 8, 5, 3, 1):
        for y in range(SIZE - 1, -1, -1) if upwards else range(SIZE):
            for x in (right, right - 1):
                if grid[y][x] is None:
                    grid[y][x] = (next(bits) == "1") != ((x + y) % 2 == 0)
        upwards = not upwards
    return [[bool(module) for module in row] for row in grid]


def svg(text: str) -> str:
    """Return the QR code with its quiet zone as an SVG element."""
    path = "".join(
        f"M{x + 4} {y + 4}h1v1h-1z"
        for y, row in enumerate(matrix(text))
        for x, dark in enumerate(row)
        if dark
    )
    side = SIZE + 8
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {side} {side}" role="img"'
        ' aria-label="HomeKit pairing code" shape-rendering="crispEdges">'
        f'<path fill="#fff" d="M0 0h{side}v{side}H0z"/><path fill="#000" d="{path}"/></svg>'
    )
