"""Stops several harmless-looking answers from adding up to one person.

Refusing counts under 10 is not enough. Ask "how many have diabetes?" (382) and then "how many
have diabetes and are not on drug X?" (381), subtract, and you have learned about one patient.

A cohort is stored as a Python integer used as a set of bits: bit i is 1 if patient i is in it.
Before an answer is released we ask: with this answer added, could anybody combine the released
counts by adding and subtracting to get the exact size of a group of 1 to 9 people?

How we decide. Patients who appear in exactly the same released cohorts form a "block". A group
can be worked out only if its yes/no pattern over the blocks is a weighted sum of the released
cohorts' patterns. That is a linear algebra question, so we answer it with row reduction.
"""

from airlock.privacy import MIN_GROUP

# Row reduction uses whole numbers modulo a large prime: exact, and no rounding errors.
PRIME = (1 << 61) - 1


def blocks_of(cohorts: list[int], everyone: int) -> list[int]:
    """Split all patients into blocks that no released cohort tells apart."""
    blocks = [everyone]
    for cohort in cohorts:
        blocks = [part for b in blocks for part in (b & cohort, b & ~cohort) if part]
    return blocks


def reduce(vector: list[int], basis: dict[int, list[int]]) -> list[int]:
    """Subtract basis rows from the vector until none of their lead columns are left."""
    for lead, row in basis.items():
        if factor := vector[lead]:
            vector = [(v - factor * r) % PRIME for v, r in zip(vector, row, strict=True)]
    return vector


def build_basis(vectors: list[list[int]]) -> dict[int, list[int]]:
    basis: dict[int, list[int]] = {}
    for vector in vectors:
        vector = reduce(vector, basis)
        lead = next((i for i, v in enumerate(vector) if v), None)
        if lead is not None:
            inverse = pow(vector[lead], -1, PRIME)
            basis[lead] = [v * inverse % PRIME for v in vector]
    return basis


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
        if cohort in self.released:
            return None
        if self._exposes_small_group([*self.released, cohort]):
            return "subtraction"
        return None

    def release(self, cohort: int) -> None:
        if cohort not in self.released:
            self.released.append(cohort)

    @staticmethod
    def _exposes_small_group(cohorts: list[int]) -> bool:
        everyone, newest = cohorts[0], cohorts[-1]
        # A cohort that sits inside another one: their difference is a plain subtraction.
        for older in cohorts[:-1]:
            for extra in (older & ~newest, newest & ~older):
                nested = older & newest in (older, newest)
                if nested and 0 < extra.bit_count() < MIN_GROUP:
                    return True
        # Any mix of adding and subtracting that lands on one small block.
        blocks = blocks_of(cohorts, everyone)
        small = [i for i, block in enumerate(blocks) if block.bit_count() < MIN_GROUP]
        if not small:
            return False
        basis = build_basis([[int(bool(b & c)) for b in blocks] for c in cohorts])
        for i in small:
            target = [int(i == j) for j in range(len(blocks))]
            if not any(reduce(target, basis)):
                return True
        return False
