"""Compare the C++ integer AMM kernel against Python's arbitrary precision."""
import random
import subprocess
import sys


def main():
    maximum = (1 << 128) - 1
    reserve_maximum = (1 << 112) - 1
    cases = [
        (maximum, maximum, maximum, 0),
        (maximum, 1, reserve_maximum, 1),
        (1, 1, maximum, 0),
        (reserve_maximum, reserve_maximum, reserve_maximum, 9999),
        (1, 1, 1, 10000),
        (0, 0, 0, 30),
        ((1 << 22) - 1, (1 << 28) - 1, (1 << 28) - 1, 1),
        (1 << 23, 1 << 28, 1 << 28, 1),
        ((1 << 63) - 1, 1, 1, 9999),
    ]
    generator = random.Random(42)
    for bits in (16, 32, 64, 112, 128):
        for _ in range(2500):
            cases.append((
                generator.getrandbits(bits),
                generator.getrandbits(bits) | 1,
                generator.getrandbits(bits) | 1,
                generator.randrange(10001),
            ))
    payload = "".join(f"{size} {rin} {rout} {fee}\n" for size, rin, rout, fee in cases)
    result = subprocess.run(
        [sys.argv[1], "--quote-stream"], input=payload, text=True, capture_output=True, check=True
    )
    actual = [int(value) for value in result.stdout.splitlines()]
    if len(actual) != len(cases):
        raise AssertionError(f"received {len(actual)} quotes for {len(cases)} vectors")
    for number, (size, rin, rout, fee) in enumerate(cases):
        adjusted = size * (10000 - fee)
        expected = adjusted * rout // (rin * 10000 + adjusted) if size and rin and rout and fee < 10000 else 0
        if actual[number] != expected:
            raise AssertionError(f"quote {number} {cases[number]}: {actual[number]} != {expected}")
    print(f"PASS {len(cases)} deterministic quotes versus Python integer reference")


if __name__ == "__main__":
    main()
