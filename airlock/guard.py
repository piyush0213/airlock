"""Stops several harmless-looking answers from adding up to a few people.

Refusing counts under 10 is not enough. Ask "how many have diabetes?" (382) and then "how many
have diabetes and are not on drug X?" (381), subtract, and you have learned about one patient.

A cohort is stored as a Python integer used as a set of bits: bit i is 1 if patient i is in it.
Before an answer is released we ask: with this answer added, could anybody combine the released
counts by adding and subtracting to get the exact size of a group of 1 to 9 people?

How we decide:
1. Patients who are in exactly the same released cohorts form a "block". Released counts can
   never tell them apart, so every group that can be worked out is made of whole blocks.
2. Write each cohort as a row of 0s and 1s, one column per block, biggest block first.
3. Row reduce. Rows that start in a small block are the mixes of counts in which all the big
   blocks cancel out. Only these can describe a small group.
4. Look for a mix of those rows that is a plain group (only 0s and 1s) of fewer than 10 people.

Keeping past answers and checking them with matrices is known as query auditing (Chin and
Ozsoyoglu, "Auditing and Inference Control in Statistical Databases", 1982). They protect single
values. This version protects every group under 10.
"""

import numpy as np

from airlock.privacy import MIN_GROUP

# Row reduction uses whole numbers modulo a large prime, so there are no rounding errors.
# This prime is the largest whose products still fit in a 64-bit whole number.
PRIME = (1 << 31) - 1
MAX_STEPS = 20_000  # if the search in step 4 gets longer than this, refuse to be safe


def blocks_of(cohorts: list[int], everyone: int) -> list[int]:
    """Split all patients into blocks that no released cohort tells apart. Biggest first."""
    blocks = [everyone]
    for cohort in cohorts:
        blocks = [part for b in blocks for part in (b & cohort, b & ~cohort) if part]
    return sorted(blocks, key=int.bit_count, reverse=True)


def row_reduce(table: np.ndarray) -> tuple[np.ndarray, list[int]]:
    """Return the reduced rows and the lead column of each.

    A row has a 1 in its lead column, 0 before it, and every other row has 0 in that column.
    """
    table, leads = table.copy(), []
    for column in range(table.shape[1]):
        done = len(leads)
        if done == len(table):
            break
        candidates = np.flatnonzero(table[done:, column])
        if len(candidates) == 0:
            continue
        pivot = done + candidates[0]
        table[[done, pivot]] = table[[pivot, done]]
        table[done] = table[done] * pow(int(table[done, column]), -1, PRIME) % PRIME
        others = np.flatnonzero(table[:, column])
        others = others[others != done]
        table[others] = (table[others] - table[others, column, None] * table[done]) % PRIME
        leads.append(column)
    return table[:len(leads)], leads


def exposes_small_group(cohorts: list[int], everyone: int) -> bool:
    """Can these counts be added and subtracted to give the size of a group of 1 to 9 people?"""
    blocks = blocks_of(cohorts, everyone)
    sizes = np.array([block.bit_count() for block in blocks])
    if sizes[-1] >= MIN_GROUP:
        return False
    table = np.array([[bool(b & c) for b in blocks] for c in cohorts], dtype=np.int64)
    rows = [(sizes[lead], row) for row, lead in zip(*row_reduce(table), strict=True)
            if sizes[lead] < MIN_GROUP]

    # In its lead column a row is the only one that is not 0. So a mix that has only 0s and 1s
    # uses each row either once or not at all, and holds at least the lead blocks of its rows.
    to_try = [(0, 0, np.zeros(len(blocks), dtype=np.int64))]  # (next row, people so far, mix)
    steps = 0
    while to_try:
        start, people, mix = to_try.pop()
        for i in range(start, len(rows)):
            size, row = rows[i]
            if people + size >= MIN_GROUP:
                continue
            steps += 1
            if steps > MAX_STEPS:
                return True
            new = (mix + row) % PRIME
            if new.max() == 1 and sizes[new == 1].sum() < MIN_GROUP:
                return True
            to_try.append((i + 1, people + size, new))
    return False


class Guard:
    """Remembers every released cohort and refuses answers that would expose a small group."""

    def __init__(self, everyone: int):
        self.everyone = everyone
        # The total number of patients is public, so it counts as released from the start.
        self.released = [everyone]

    def refusal(self, cohort: int) -> str | None:
        """Return why this cohort's count must not be released, or None if it is fine."""
        if cohort.bit_count() < MIN_GROUP:
            return "small_group"
        # A new question with exactly the same patients as an earlier one: the equal counts would
        # show that nobody is in one group and not in the other. Zero is a small group too.
        if cohort in self.released:
            return "subtraction"
        if exposes_small_group([*self.released, cohort], self.everyone):
            return "subtraction"
        return None

    def release(self, cohort: int) -> None:
        self.released.append(cohort)
