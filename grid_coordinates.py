"""
grid_coordinates.py
────────────────────────────────────────────────────────────────────────────
Convert Rust+ world coordinates to in-game map grid references (e.g. "K15").

How the Rust grid works:
- Every grid square is 146.28571 m (map size / ~146.3 squares across)
- Columns are letters from the LEFT edge: A..Z, then AA, AB, ...
- Rows are numbers from the TOP edge: 0, 1, 2, ...
- Rust+ coordinates have (0, 0) in the BOTTOM-left corner, so the row is
  computed from (map_size - y)
"""

from typing import Tuple

GRID_CELL_SIZE = 146.28571428571428


def grid_count(map_size: int) -> int:
    """Number of grid squares across the map."""
    return max(1, int(map_size // GRID_CELL_SIZE))


def column_to_letter(col: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA, 27 -> AB ..."""
    result = ""
    col += 1
    while col > 0:
        col -= 1
        result = chr(ord("A") + (col % 26)) + result
        col //= 26
    return result


def letter_to_column(letters: str) -> int:
    col = 0
    for ch in letters.upper():
        col = col * 26 + (ord(ch) - ord("A") + 1)
    return col - 1


def world_to_grid(x: float, y: float, map_size: int) -> str:
    """World coordinates -> grid reference, e.g. (1000, 3200) on 4500 -> 'G8'."""
    if not map_size:
        return "?"
    cells = grid_count(map_size)
    col = int(x // GRID_CELL_SIZE)
    row = int((map_size - y) // GRID_CELL_SIZE)
    col = max(0, min(col, cells - 1))
    row = max(0, min(row, cells - 1))
    return f"{column_to_letter(col)}{row}"


def grid_to_world(grid_ref: str, map_size: int) -> Tuple[float, float]:
    """Grid reference -> world coordinates of the centre of that square."""
    letters = "".join(c for c in grid_ref if c.isalpha())
    digits = "".join(c for c in grid_ref if c.isdigit())
    if not letters or not digits:
        raise ValueError(f"Invalid grid reference: {grid_ref}")
    col = letter_to_column(letters)
    row = int(digits)
    x = (col + 0.5) * GRID_CELL_SIZE
    y = map_size - (row + 0.5) * GRID_CELL_SIZE
    return x, y


def is_outside_map(x: float, y: float, map_size: int) -> bool:
    return x < 0 or y < 0 or x > map_size or y > map_size


def distance(x1: float, y1: float, x2: float, y2: float) -> float:
    return ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5


def describe_position(x: float, y: float, map_size: int) -> str:
    """Grid ref, or a hint when the position is off the map (e.g. at sea)."""
    if is_outside_map(x, y, map_size):
        return "outside the map"
    return world_to_grid(x, y, map_size)


if __name__ == "__main__":
    size = 4500
    for pt in [(0, size), (size, 0), (size / 2, size / 2), (1000, 3200)]:
        g = world_to_grid(*pt, size)
        print(pt, "->", g, "->", tuple(round(v) for v in grid_to_world(g, size)))
